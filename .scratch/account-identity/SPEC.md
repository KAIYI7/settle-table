# Account identity foundation (roadmap Phases 0–1): bounded specification

Status: **Accepted by the orchestrator, 2026-12-07.** Revised the same day after independent review (finding 1: re-key eviction; findings 2–7: hardening). Risk class **HIGH**: authentication, session management, persistence and an additive schema migration.
Roadmap: [ACCOUNT_IDENTITY_AND_MY_MEALS.md](../../docs/plans/ACCOUNT_IDENTITY_AND_MY_MEALS.md). Decision record: [ADR 0001](../../docs/adr/0001-account-identity-providers.md).

## 1. Objective

Add optional persistent accounts to the authority layer so that later slices can ship sign-up, login and My Meals without changing the financial core. This slice covers storage and authority only. It adds no HTTP route, cookie, UI or deployment change, so production behaviour stays the same until Phase 2 wires it in.

## 2. Product decisions this slice depends on

- **Sign-in methods (owner, 2026-12-07):** support both **Google Sign-In** and **email + password**. The owner delegated the exact combination to the orchestrator, which chose to support both on one provider-agnostic account core.
- Guests can still join, claim and view meals with no account. Nothing in this slice changes the guest path.

## 3. In scope

1. Additive tables: `accounts`, `account_identities`, `account_passwords`, `account_sessions`, `account_meal_memberships`, `account_login_throttle`.
2. A new module `settletable/identity.py` with email normalization, the password policy, a scrypt password hasher and account-token helpers. It never touches SQLite.
3. `Authority` methods:
   - `register_password_account(email, password, display_name, *, session_ttl)` → `AccountSessionGrant`
   - `sign_in_with_password(email, password, *, session_ttl)` → `AccountSessionGrant`
   - `sign_in_with_verified_identity(provider, subject, *, email, email_verified, display_name, session_ttl)` → `AccountSessionGrant`
   - `authenticate_account(account_credential)` → `AccountInfo`
   - `revoke_account_session(account_credential)` (log out this device)
   - `revoke_all_account_sessions(account_credential)` (log out everywhere)
   - `change_password(account_credential, current_password, new_password)`
   - `bind_meal_membership(account_credential, meal_credential, meal_id)` (guest-to-account upgrade)
   - `bootstrap(..., account=AccountCredential | None)` binds the organizer to the account in the same transaction.
4. Every existing meal-scoped method that takes a meal credential also accepts an `AccountCredential`. It is checked inside the same SQLite transaction (roadmap §8.2, "extended first-class authority seam").

## 4. Out of scope (later slices)

HTTP routes, cookies, dual-cookie conflict resolution, CSRF, per-IP rate limits, the Google OAuth code exchange and ID-token validation, binding during invitation redemption or join-request claims, My Meals queries and UI, the admin recovery CLI, email verification and password reset by email, account deletion, and linking a second provider to an existing account.

## 5. Data model

All tables live in the existing SQLite database and are created with `CREATE TABLE IF NOT EXISTS`. Opening an existing database adds them without touching existing rows. Provider names and association methods are checked in code, not with SQL `CHECK`, so adding providers later needs no table rebuild.

```sql
accounts(id TEXT PK, email TEXT COLLATE NOCASE, email_verified_at REAL,
         display_name TEXT NOT NULL, created_at REAL NOT NULL, status TEXT NOT NULL DEFAULT 'active')
UNIQUE INDEX accounts(email) WHERE email IS NOT NULL AND email_verified_at IS NOT NULL
account_identities(id TEXT PK, account_id FK, provider TEXT, provider_subject TEXT,
                   provider_email TEXT, created_at, last_used_at, UNIQUE(provider, provider_subject))
account_passwords(account_id PK FK, scheme TEXT, n INT, r INT, p INT, salt BLOB, hash BLOB, updated_at REAL,
                  version INT)   -- bumped only by change_password
account_sessions(verifier BLOB PK, account_id FK, created_at, expires_at, revoked, last_active_at)
account_meal_memberships(account_id FK, meal_id FK, participant_id, associated_at,
                         association_method TEXT, revoked INT,
                         PK(account_id, meal_id), UNIQUE(meal_id, participant_id),
                         FK(meal_id, participant_id) → participants)
account_login_throttle(key BLOB PK, failures INT, window_start REAL, locked_until REAL)
```

The organizer role is **never stored** on memberships. It is always read from `participants.organizer` at authentication time.

## 6. Invariants

- **I1 Secrets:** Account session tokens are 43-character `secrets.token_urlsafe(32)` values. Only `SHA-256(b"settletable-account-session-v1\0" + token)` is stored. Tokens never appear in `repr`, errors, logs or the database.
- **I2 Domain separation:** An account token used as a meal credential, or the other way round, never authenticates. The two token types are kept apart by type (`AccountCredential` versus `str`) and by hash domain.
- **I3 Meal authorization:** An `AccountCredential` authorizes a meal action only if one transaction confirms all of the following: the session is unrevoked and unexpired, the account is `active`, the membership for that meal is unrevoked, and the participant is `active`. Otherwise the action fails with `invalid_session`. The role comes from `participants.organizer`.
- **I4 No name or email matching:** Memberships are created only by possession, through the bootstrap creator or a valid guest session for that exact meal. No path links an account to a participant by name or email.
  An organizer may bind their own seat with a live organizer session. That session already carries full organizer authority, so binding grants nothing new. This settles the roadmap's §9.3 versus §10 conflict in favour of §9.3. Binding leaves the guest session valid; in Phase 2 the transport decides whether to clear the guest cookie.
- **I5 One seat per account per meal, one account per seat:** Enforced by the primary key and the unique constraint. A seat the organizer revoked can change hands: once the organizer re-issues it (by invitation), whoever holds the new guest session may bind it. An account whose own seat was revoked may bind the new seat the organizer gives it.
- **I6 Revocation cannot be bypassed:** `RevokeSession` and `RevokeMembership` on a participant also revoke any account membership bound to that participant in that meal. Every path that re-keys a seat also revokes the account membership on that seat: invitation redemption, join-request claim and organizer claim or recovery. A re-key evicts the old holder in the guest model, and must do the same to a bound account; otherwise an account bound through a leaked link would survive recovery. This matters most for the organizer seat, which `RevokeSession` cannot target. This includes an account's own seat: a creator who opens their own organizer-claim or recovery link is evicted too, and must re-bind with the new guest session. Phase 2 should re-bind automatically when a signed-in user redeems or claims. A revoked membership comes back only by binding a new guest session, which the organizer must issue.
- **I7 Guest-only operations:** `rotate_session` rotates a guest meal session and rejects account credentials with `invalid_session`.
- **I8 No auto-linking by email:** Password emails are unverified, because no email provider exists yet. Google sign-in therefore never attaches to an existing password account with the same email. Each provider identity owns its own account until an explicit, authenticated linking flow exists (a later slice). This blocks account pre-hijacking.
- **I9 Hashing outside the write lock:** scrypt always runs outside any SQLite transaction. Each write re-checks its inputs inside `BEGIN IMMEDIATE`. A password changed between the read and the write makes the login fail. A `version` counter detects this; only `change_password` bumps it, so a concurrent rehash of the same password does not.
- **I10 Financial isolation:** `settletable/calculation.py`, the ledgers, triggers and command digests are byte-for-byte unchanged.

## 7. Password policy and hashing

- Email: trimmed and lowercased ASCII, at most 254 characters, a local part of at most 64 characters, and a dotted domain. Non-ASCII addresses are rejected for now (`invalid_email`).
- Password: NFKC-normalized, 12–128 code points, with no composition rules (NIST SP 800-63B). It must not be on the built-in common-password list and must not equal the email or its local part (`weak_password`). Control characters are rejected.
- Hash: `hashlib.scrypt` with N=2^17, r=8, p=1, a 16-byte salt and a 32-byte key (the OWASP minimum). Parameters are stored per row, and a successful login rehashes any row weaker than current policy. Compares use `hmac.compare_digest`. A process-wide semaphore allows two concurrent hashes; a hash waits at most 10 s, then fails with `busy`. Parameters are bounded (N ≤ 2^20, r ≤ 32, p ≤ 16, memory ≤ 1 GiB). Malformed stored parameters verify as false, and scrypt errors map to `storage_error`. The timing dummy is built lazily on the first unknown-email sign-in, once per process, so guest-only processes never pay for it.

## 8. Login and abuse rules

- Unknown email or wrong password both return `invalid_credentials`. An unknown email still runs a dummy scrypt so the timing matches.
- Throttle key: `SHA-256(b"settletable-login-throttle-v1\0" + normalized_email)`. It applies whether or not the account exists, so it reveals nothing.
- Policy: 10 failures within 15 minutes lock that email for 15 minutes (`login_throttled`). The lock is checked before hashing and again inside the write transaction, both for sign-in and for `change_password`. A correct password during the lock is still rejected. A success resets the counter. Expired rows are pruned as new ones are written.
- Sign-up returns `account_exists` for an email that already has a password login. This enumeration is accepted for now; Phase 2 adds per-IP limits on the route.
- Suspended or deleted accounts fail every sign-in and authentication with `invalid_credentials` or `invalid_session`.

## 9. Sessions

- Default TTL 30 days; the allowed range is 300 s to 90 days. Expiry is absolute.
- At most 20 active sessions per account. Creating a 21st revokes the oldest, and expired rows for that account are deleted.
- `authenticate_account` refreshes `last_active_at` at most once every 5 minutes. It does this outside a transaction with `busy_timeout=0`, so it never waits on a contended lock. Meal-scoped authentication never writes.
- `change_password` requires the current password. It revokes every other session for the account and keeps the calling one.

## 10. Google identity seam

`sign_in_with_verified_identity` trusts its caller to have validated the provider assertion. In Phase 2 that caller is the OIDC adapter: authorization code flow with PKCE, the ID token received directly from Google's token endpoint over TLS, and `iss`/`aud`/`exp`/`nonce` checked. This slice accepts only `provider='google'`, and checks the subject (1–255 visible ASCII characters), the email and the display name. The first sign-in creates an account. `accounts.email` is set only when `email_verified` is true and no other verified account already holds that address; otherwise it stays NULL.

## 11. Acceptance tests

New files: `tests/test_account_identity.py` (functional) and `tests/test_account_adversarial.py`. They cover:
- Schema migration on an existing database, with no change to existing rows.
- Register, sign in, authenticate, log out, log out everywhere, change password, and the session cap.
- Generic errors, the dummy hash for unknown emails, throttle lock and reset, and a lock that blocks a correct password.
- Account credentials on snapshot/apply/organizer operations; the role comes from `participants.organizer`; a revoked membership, inactive participant, suspended account or expired session is rejected.
- `RevokeSession` and `RevokeMembership` cascade to the membership; invitation, join-claim and organizer-claim re-keys evict a bound account; `rotate_session` rejects account credentials.
- Binding: wrong meal, another account's seat, a second seat in the same meal, an expired guest session and an idempotent re-bind.
- Bootstrap binding is atomic: an invalid account credential means no meal is created.
- Token type confusion in both directions; no secret in `repr`; only hashes in the database.
- A concurrent password change between read and write rejects the login.
- The full existing suite stays green, and `calculation.py` is unchanged.
