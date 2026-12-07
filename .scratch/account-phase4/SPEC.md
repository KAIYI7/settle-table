# Admin recovery, signed-in devices, audit log and hardening (roadmap Phase 4): bounded specification

Status: **Accepted by the orchestrator, 2026-12-07.** Risk class **HIGH** for every slice: authentication, session management, an offline privileged tool, concurrency and an additive schema migration.
Builds on: [Phase 1 spec](../account-identity/SPEC.md) (invariants I1–I10), [Phase 2 routes](../account-auth-routes/SPEC.md), [sign-in UI](../account-login-ui/SPEC.md) and [My Meals](../my-meals/SPEC.md). Roadmap: [ACCOUNT_IDENTITY_AND_MY_MEALS.md](../../docs/plans/ACCOUNT_IDENTITY_AND_MY_MEALS.md) §9.3, §12 Phase 4 and §13.

## 1. Objective and slices

| PR | Slice | Sections |
| --- | --- | --- |
| A | Account security audit log, plus the offline `link-organizer` recovery CLI that writes to it | §3, §4 |
| B | Signed-in devices list and "Sign out other devices", plus the multi-context browser E2E in CI (it exercises this UI) | §5, §6 |
| C | Hardening: concurrent revocation races across the remaining account operations | §6 |

Each PR is independently reviewed, CI-green on its exact head and merged with `--no-ff`.

## 2. Off by default; nothing changes for guests

- The HTTP surface added here (two routes in §5) exists only when `SETTLETABLE_ACCOUNTS_ENABLED=1`. With accounts off both return `404 not_found`, like every other `/api/auth/*` route.
- The schema additions (§3.1, §5.1) are additive and run on every start, like the Phase 1 tables. They are empty and unused while accounts are off.
- `settletable/calculation.py`, the financial ledgers and guest meal sessions are untouched.
- The admin CLI has no HTTP exposure: `transport.py` and `wsgi.py` never import `settletable.admin`.

## 3. Account security audit log (PR A)

### 3.1 Table

```sql
CREATE TABLE IF NOT EXISTS account_audit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at REAL NOT NULL,
    event TEXT NOT NULL,
    account_id TEXT,          -- NULL when no account is known (failed sign-in for an unknown email)
    meal_id TEXT,
    participant_id TEXT,
    detail TEXT);
CREATE INDEX IF NOT EXISTS idx_account_audit_account ON account_audit_events(account_id, id);
```

No foreign keys: an audit row must never block a future account or meal deletion, and must never fail because the row it describes is gone.

### 3.2 Events

`event` and `detail` come from a fixed vocabulary validated in code (`_AUDIT_EVENTS`). Anything else is a programming error (`storage_error`), so request text can never reach the table.

| Event | When | account_id | meal / participant | detail |
| --- | --- | --- | --- | --- |
| `account_created` | password sign-up; first Google sign-in (this creates the account and its Google identity) | new account | — | `password` \| `google` |
| `signin_succeeded` | password or Google sign-in to an existing account | yes | — | `password` \| `google` |
| `signin_failed` | wrong password (row written with the existing failure counter) | the account when the email has a password login, else NULL | — | `password` |
| `signin_failed` | Google callback rejected after a valid pending sign-in was found, or the authority refused the identity (for example a suspended account) | NULL | — | `google_cancelled` \| `google_exchange_failed` \| `google_token_invalid` \| `signin_failed` |
| `password_changed` | password change committed | yes | — | — |
| `signed_out` | `POST /api/auth/logout` revoked a live (unexpired) session | yes | — | — |
| `signed_out_everywhere` | `POST /api/auth/logout-all` | yes | — | — |
| `signed_out_other_devices` | `POST /api/auth/logout-others` (§5) | yes | — | — |
| `seat_linked` | a seat is bound to an account | yes | yes | `creator` \| `verified_link` |
| `seat_unlinked` | a live binding is revoked because the organizer revoked or re-keyed the seat | yes | yes | `seat_revoked` \| `seat_rekeyed` |
| `admin_linked_organizer` | `link-organizer --confirm` (§4) | yes | yes | `cli` |

Notes:
- **Google link.** There is no flow that adds Google to an existing account (I8: accounts are never linked by email). The only Google binding is the first Google sign-in, recorded as `account_created` with detail `google`.
- Re-sign-in over an existing cookie revokes the old token (no fixation). That revocation is not a sign-out and is not recorded.
- Locked-out attempts (`login_throttled`) are not recorded; the failures that caused the lock are.
- `seat_linked` covers every binding path: creating a meal while signed in, the explicit "Save to my account", and the automatic link after invitation, join-claim or organizer-claim redemption (they all go through `bind_meal_membership` or bootstrap).

### 3.3 Invariants

- **A1 — same transaction.** Every row is written inside the transaction that performs the event, so a rolled-back operation leaves no row and a committed one always has its row. The only exception is the Google callback failure, which has no other write; it is recorded best-effort in its own transaction, and a failure to record never changes the redirect.
- **A2 — no secrets.** Rows never contain passwords, tokens, verifiers, session ids, emails, IP addresses, user-agent strings or any request text. Account, meal and participant ids are already opaque.
- **A3 — bounded growth.** After each insert, in the same transaction:
  - each account keeps its newest 50 `signin_failed` rows and its newest 200 other rows;
  - rows with no account keep the newest 1,000 (an attacker hammering unknown emails or the callback can only churn this pool, never evict account history);
  - the whole table keeps the newest 200,000 rows as a backstop. It counts rows, not ids (pool pruning deletes rows, so ids grow faster than the table), and runs on every 1,000th insert because the count scans the primary key.
  All pruning uses the `(account_id, id)` index or the primary key.
- **Accepted risk (review N1).** Any table-wide count cap can be pushed by someone who controls many accounts: about 800 accounts with about 250 events each would start the total backstop and trim the oldest rows table-wide. Registration (5 per hour per IP), the global scrypt budget and per-IP limits make that days of multi-IP effort for no gain beyond trimming old history. Accepted; revisit with the retention decision (§15.2).
- **A4 — not exposed over HTTP.** No route reads the table. The owner reads it with the offline CLI (§4.3).

## 4. Offline organizer recovery CLI (PR A)

### 4.1 Commands

```
python -m settletable.admin find-account   --db PATH --email EMAIL
python -m settletable.admin link-organizer --db PATH --meal MEAL_ID --account ACCOUNT_ID [--confirm]
python -m settletable.admin audit          --db PATH [--account ACCOUNT_ID] [--limit N]
```

- `--db` must name an existing file. The CLI never creates a database.
- `find-account` and `audit` are read-only and open the file with SQLite `mode=ro`.
- `link-organizer` without `--confirm` is a **dry run**: read-only, prints the plan, changes nothing. With `--confirm` it applies the same plan in one `BEGIN IMMEDIATE` transaction, re-checking everything inside it.
- Output goes to stdout as plain lines; errors go to stderr. Exit status: `0` done or dry run OK, `1` refused or not found, `2` usage error (argparse).
- In Docker the owner runs it inside the app container against the mounted volume, for example `docker compose exec settletable python -m settletable.admin link-organizer --db /data/settletable.sqlite --meal … --account …`. Runbook: [`docs/runbooks/account_admin.md`](../../docs/runbooks/account_admin.md). Running it while the server is up is safe: SQLite WAL serializes the write; a busy database exits `1` with `busy` and can be retried.

### 4.2 `link-organizer` rules

The plan is computed by one function used by both the dry run and the write (`plan_organizer_link`):

| Condition | Result |
| --- | --- |
| Account tables missing (accounts never enabled on this database) | refuse `accounts_not_initialized` |
| Meal does not exist | refuse `meal_not_found` |
| Meal has no single active organizer participant | refuse `no_active_organizer` |
| Account does not exist or is not `active` | refuse `account_not_found` / `account_inactive` |
| The organizer seat is already live-bound to this account | `already_linked` (nothing to write; exit 0) |
| The organizer seat is live-bound to a **different** account | refuse `seat_held_by_other_account` |
| The account already holds a live **different** seat in this meal | refuse `account_holds_other_seat` |
| Otherwise | `link`: insert the membership (method `admin_link`), replacing any revoked row for this seat or this account in this meal, and write `admin_linked_organizer` |

- `--confirm` first runs the read-only plan; a refusal exits before the database is opened for writing (the `Authority` constructor migrates the schema), so refusals never change anything, even on the wrong file.
- Replacing a live binding is deliberately not offered: deciding between two accounts is a human judgement. The app cannot remove an organizer seat from an account; it changes hands only when a new organizer link is issued and redeemed.
- The CLI does not touch guest sessions, organizer claim links or any financial table. The organizer's role still comes only from `participants.organizer` (I-role invariant).
- The membership's `association_method` is `admin_link`; the column has no CHECK constraint, so no table rebuild.
- Printed plan: meal id, organizer participant id and name, account id, account display name and status, and the action. No email unless the owner searched by it, no tokens.

### 4.3 `find-account` and `audit`

- `find-account --email` matches, case-insensitively, the account email, a password login's email, or a Google identity's email. It prints each match: account id, display name, status, sign-in methods, created time. Several matches are all printed (unverified emails can repeat).
- `audit` prints the newest events, newest first (default 50, at most 1,000), optionally for one account: time (UTC ISO), event, account id, meal id, participant id, detail.

## 5. Signed-in devices (PR B)

### 5.1 Device label

- `account_sessions` gains `device_label TEXT` (additive `ALTER TABLE`, NULL for existing sessions).
- The label is computed server-side from `User-Agent` (first 512 characters) by `identity.device_label()` into a fixed vocabulary (`identity.DEVICE_LABELS`): browser ∈ {Chrome, Edge, Firefox, Safari, Samsung Internet, Opera} and OS ∈ {Windows, macOS, Android, iOS, iPadOS, ChromeOS, Linux}, rendered as `"<browser> on <os>"`, `"<browser>"`, `"<os> device"` or NULL. The raw User-Agent is never stored, logged or returned. The authority rejects any label outside the vocabulary.
- Set when the session is issued (password sign-up, password sign-in, Google sign-in). IP addresses are not stored (privacy; roadmap's `ip_prefix` is dropped).

### 5.2 Routes (accounts on)

| Route | Body | Result |
| --- | --- | --- |
| `GET /api/auth/sessions` | — | `200 {ok, sessions:[{current, device, created_at, last_active_at, expires_at}]}` |
| `POST /api/auth/logout-others` | `{}` | `200 {ok, revoked: <count>}`; the current session stays signed in |

- Both: no account cookie, a dead, revoked, expired or suspended session, or a bearer header → `401 invalid_session` (a dead account cookie is cleared; with a bearer header the cookie is not read, so it is left as it is, as for `logout-all`). Accounts off → `404`.
- POST keeps the existing CSRF rules and the strict empty-object body.
- `sessions` lists only live sessions of the caller's account (`revoked = 0`, not expired), at most 20 (the per-account cap), the current one first, then by `last_active_at` descending.
- **D1 — no secrets.** Entries carry no verifier, token, hash, session id or account id. There is no per-session revoke handle, so no identifier is needed.
- **D2 — own sessions only.** The account comes only from the cookie's session, inside the same read transaction.
- **D3 — keep current.** `revoke_other_account_sessions` revokes every other live session of the account in one write transaction that first re-authenticates the current session; a session revoked concurrently cannot sign out the others (`invalid_session`).

### 5.3 UI (`#/account`)

The device list lives on the account page, which My Meals already links to as "Account settings" (the roadmap's "in My Meals" is satisfied by that link without crowding the meal list).

- Card "Signed-in devices": one row per session with the label ("Unknown device" when NULL), a "This device" tag on the current one, "Active now" / "Active 25 min ago" / "Active 3 h ago" / "Active on 12 Dec 2026" from `last_active_at`, and "Signed in <date>". `last_active_at` is stored at most every 5 minutes, so anything within 10 minutes reads "Active now"; the current device always does.
- Stored labels outside the vocabulary are shown as "Unknown device" (the authority filters them).
- "Sign out other devices" appears only when there is more than one session. One tap, no confirm (this device stays signed in, and others can sign in again); afterwards the list reloads, a status line says how many were signed out and takes focus, and "Only this device is signed in." replaces the button.
- `signed_out_other_devices` is audited only when at least one session was revoked, so repeated presses cannot churn the account's audit history.
- Loading, error (with retry) and stale-response handling follow the My Meals pattern: a response arriving after the person left the page is dropped.
- 44px targets and no horizontal overflow at 320, 375, 390 and 430px.

## 6. Hardening (PR C, plus the tests in A and B)

- **Failure injection during account linking:** for bootstrap-with-account, `bind_meal_membership` (explicit save and automatic link after redemption) and `link-organizer`: a failure at `before_commit` leaves no membership and no audit row; a failure at `after_commit` reports `commit_uncertain` and the membership and its audit row are both present. A SQLite error raised by the audit insert rolls back the whole operation.
- **Concurrent revocation (`threading.Barrier`), separate `Authority` connections per thread:**
  - two devices press "Sign out other devices" at once: exactly one survives;
  - "Sign out other devices" racing a new sign-in on a third device: the new session is either revoked or survives, but the list and authentication always agree;
  - log out everywhere racing meal reads through the account: after it commits, every later read is `invalid_session`;
  - a password change racing "Sign out other devices": exactly one of the two devices stays signed in, every other session is ended, and the password changed exactly when the changing device is the one left (if the sign-out commits first, the change is refused with `invalid_session` and the old password still works).
- **Multi-context browser E2E** `tools/verify_account_and_my_meals_flow.mjs` (roadmap §13.3), in CI: Alice (profile A) creates meal 1; Bob (profile B) signs up, joins meal 1 by invitation, sees it in My meals, creates meal 2 and switches between them with no 401; Bob signs in on profile C, both devices appear on `#/account`, C signs out the other devices, B's next request is signed out while C keeps working; 44px and no overflow at 320, 375, 390 and 430px on `#/account` and `#/my-meals`.

## 7. Out of scope / owner decisions

- Formal computer-use UAT on the live site: a checklist is prepared for the owner (`.scratch/account-phase4/UAT_CHECKLIST.md`); nothing is run against production.
- Account retention and audit retention by age (roadmap §15.2) are not decided here; the audit log is bounded by count only.
- Deploying is the owner's decision.
