# Account sign-in routes and Google sign-in (roadmap Phase 2): bounded specification

Status: **Accepted by the orchestrator, 2026-12-07.** Revised the same day after independent review: one major finding (M1) and six minor ones (m1–m6), all fixed. The re-review found two more minor issues introduced by those fixes, also fixed. Risk class **HIGH**: authentication, session cookies, CSRF, an outbound OIDC exchange and authorization resolution on every meal route.
Builds on: [Phase 1 spec](../account-identity/SPEC.md) (invariants I1–I10 still hold). Roadmap: [ACCOUNT_IDENTITY_AND_MY_MEALS.md](../../docs/plans/ACCOUNT_IDENTITY_AND_MY_MEALS.md) §8–§10 and Phase 2. Decision: [ADR 0001](../../docs/adr/0001-account-identity-providers.md).

## 1. Objective

Expose the Phase 1 account authority over HTTP:
- email + password sign-up and login, logout, log out everywhere and password change;
- Google sign-in (OIDC authorization code flow with PKCE);
- the `settletable_account` cookie and resolution of the account and guest cookies on meal routes;
- explicit guest-to-account linking, plus automatic linking when a signed-in user creates a meal, redeems an invitation, claims a join request or claims an organizer link.

There is no UI in this slice. The login screens are the next slice.

## 2. Off by default

Accounts are enabled only when `SETTLETABLE_ACCOUNTS_ENABLED=1`. Any other non-empty value other than `0` fails startup.

When accounts are off:
- every `/api/auth/*` route and `associate-account` returns `404 not_found`;
- the `settletable_account` cookie is never read.

Every existing route then behaves byte-for-byte as before, so merging and redeploying changes nothing until the owner turns accounts on.

Google sign-in additionally needs `SETTLETABLE_GOOGLE_CLIENT_ID` and `SETTLETABLE_GOOGLE_CLIENT_SECRET`. While accounts are on, startup fails when only one of the two is set or either is malformed.

While accounts are off, the Google settings are ignored. This lets the owner add the secret to the production `.env` before enabling the feature without stopping a container restart, since this laptop is the production host.

`SETTLETABLE_GOOGLE_REDIRECT_URI` defaults to `<server origin>/api/auth/google/callback`. It must be `https`; only `localhost` and `127.0.0.1` may use `http`.

The client secret is never logged or returned, and never included in `repr`.

## 3. Cookies

| Cookie | Value | Attributes |
| --- | --- | --- |
| `__Host-settletable_account` | 43-char account session token | `HttpOnly; Secure; SameSite=Strict; Path=/; Max-Age=<seconds until expiry>` |
| `__Host-settletable_oauth` | `<issued>.<state>.<nonce>.<code_verifier>.<mac>` | `HttpOnly; Secure; SameSite=Lax; Path=/; Max-Age=600` |
| `settletable_session` (unchanged) | guest meal token | `HttpOnly; Secure; SameSite=Strict; Path=/` |

- **`__Host-` prefix:** browsers accept these cookies only from this exact origin, so a sibling subdomain cannot plant ("toss") an account cookie on a user. Review finding m5.
- **Duplicates:** a request carrying either cookie more than once is treated as having none.
- **Unprefixed names:** an unprefixed `settletable_account` is never read.
- **Why `SameSite=Strict` for the account cookie:** every account-authenticated call is a same-origin fetch. Strict therefore costs nothing, and cross-site navigations never carry the cookie. This departs from the roadmap's Lax.
- **Why the OAuth cookie stays Lax:** it must ride the top-level redirect back from Google.
- **OAuth cookie signature:** the cookie is signed with HMAC-SHA256 under a random per-process key, so the callback accepts only sign-ins this process started. A restart voids pending sign-ins (re-review MINOR-1). The key lives in one process, which matches today's single gunicorn worker. Running more than one worker would need a shared key first; until then pending sign-ins could fail at random.
- **Browser support:** `__Host-` cookies on `http://localhost` work in Chrome and Firefox. Safari may refuse them, which affects local development only.

- The account token never appears in a response body.
- Every sign-in issues a fresh account token (no fixation). A previously presented account token is revoked best-effort.
- Logout always clears the cookie, even when the session was already invalid.

## 4. Routes (accounts enabled)

All POST routes keep the existing CSRF rules: `X-SettleTable-Action: 1` plus an Origin or Referer match. Bodies are strict JSON objects with exactly the listed keys; anything else is `invalid_input`.

| Route | Body | Result |
| --- | --- | --- |
| `GET /api/auth/session` | — | `{signed_in, account?, google_enabled}`; an invalid cookie is cleared |
| `POST /api/auth/register` | `email, password, display_name` | `201`, sets the account cookie |
| `POST /api/auth/login` | `email, password` | `200`, sets the account cookie |
| `POST /api/auth/logout` | `{}` | revokes this session, clears the cookie |
| `POST /api/auth/logout-all` | `{}` | revokes every session of the account, clears the cookie (also on `401`) |
| `POST /api/auth/password` | `current_password, new_password` | other sessions revoked, this one kept |
| `GET /api/auth/google/start` | — | `302` to Google, sets `settletable_oauth` |
| `GET /api/auth/google/callback` | `code, state` or `error` | `302` to `/` on success, or to `/#/signin?error=<code>` |
| `POST /api/meals/{meal}/associate-account` | `{}` | binds the guest seat to the account and clears the guest cookie |

- `account` in responses holds `display_name`, `email`, `email_verified` and `providers`. It never contains a token or an internal id.
- With accounts on, `/api/public-config` adds `accounts_enabled` and `google_signin_enabled`. With accounts off its response is unchanged.
- `docker-compose.yml` passes `SETTLETABLE_ACCOUNTS_ENABLED` (default `0`) and the three Google settings (default empty) from the host `.env`, so recreating the container with no `.env` change keeps accounts off.

New error statuses:

| Status | Codes |
| --- | --- |
| 400 | `invalid_email`, `invalid_password`, `weak_password` |
| 401 | `invalid_credentials` |
| 409 | `account_exists`, `membership_conflict`, `no_password` |
| 429 | `login_throttled` |

## 5. Per-IP limits

The limits are in-process sliding windows keyed by the client IP. The IP comes from the same `extract_client_ip` used by public meal creation. Every attempt counts, successful or not. Over the limit returns `429 rate_limit_exceeded` with `Retry-After`.

| Bucket | Limit |
| --- | --- |
| register | 5 per hour |
| login | 20 per 15 min |
| password change | 10 per 15 min |
| Google start | 20 per 15 min |
| Google callback | 30 per 15 min |
| associate-account | 30 per 15 min |
| all hashing routes (register, login, password), across all clients, counted only after the body and cookie checks pass, when a hash is about to run (re-review MINOR-2) | 60 per minute |

- **IPv6 grouping:** IPv6 clients are grouped by /64, and IPv4-mapped IPv6 addresses count as their IPv4 address. Review finding M1.
- **Bounds:** the number of tracked keys is capped; beyond 10,000 the oldest are dropped. All limits reset on restart.
- **Per-email lock:** these limits add to the Phase 1 per-email login lock; they do not replace it.
- **Hashing slots:** the HTTP app's password hasher waits at most 0.5 s for one of the two process-wide hashing slots, then fails with `503 busy`. A burst of sign-ins can therefore never park all four gunicorn threads. Review finding M1.

## 6. Meal-route credential resolution (roadmap §8.3)

Resolution runs only when all of these hold: accounts are enabled, an account cookie is present, and the request has no `Authorization` bearer.

A bearer request keeps today's guest-only semantics exactly, including on `/api/auth/*`, where the account cookie is ignored when a bearer is present. A mutating request that carries the account cookie must always pass the Origin check, even with a bearer. Review finding m4.

It applies to every authenticated meal route except `session/rotate`, which stays guest-only (Phase 1 I7). For `meal`:

1. The account does not authenticate for `meal` (invalid, expired, no membership, revoked seat): use the guest credential, exactly as today. With no guest credential, the request gets `401`.
2. The account authenticates and there is no guest credential, or the guest credential does not authenticate: act as the account.
3. Both authenticate to the **same** participant: act as the account.
4. Both authenticate to **different** participants: `409 conflicting_credentials`. The actor is never switched silently.

Resolution only chooses the credential. The route's own authority call re-authenticates it inside its transaction, so a credential revoked between the two steps still fails closed. Passive resolution never sets or clears a cookie.

## 7. Linking

- **Explicit** (`associate-account`): needs a valid account cookie and the guest cookie for that meal. It calls `bind_meal_membership`, so possession is the only proof (Phase 1 I4). On success the guest cookie is cleared. With no account or guest credential it returns `401 invalid_session`.
- **Automatic**: when a signed-in user (valid account cookie, no bearer) redeems an invitation, claims a join request or claims an organizer link, the transport first completes the guest flow as today and sets the guest cookie. It then calls `bind_meal_membership` with the new guest credential.
  - The response adds `account_linked: true`, or `account_linked: false` with `account_link_error`.
  - A failed link never undoes the redemption; the guest session remains the fallback.
  - **UI requirement (review m7):** after `account_linked: false` with `membership_conflict`, the account and the guest cookie point at different seats. Every meal route then returns `409 conflicting_credentials`. The login UI slice must offer a way out: leave the guest seat (`/api/session/clear`) or sign out.
  - Responses to requests without an account cookie are unchanged.
- **Creation**: public meal creation and loopback bootstrap check the account cookie first. When it is valid they pass it to `bootstrap(account=...)`, binding the organizer seat in the creation transaction. An invalid account cookie creates the meal as guest-only, as today.

## 8. Google sign-in

1. **Start:** generates `state` (32 bytes), `nonce` (32 bytes) and a PKCE `code_verifier` (48 bytes), all base64url. It stores them in `settletable_oauth` with the issue time and redirects to `https://accounts.google.com/o/oauth2/v2/auth` with:
   - `response_type=code` and `scope=openid email profile`;
   - the S256 `code_challenge`;
   - `prompt=select_account`.
2. **Callback:**
   - The `settletable_oauth` cookie is cleared on every outcome.
   - It must be present, well formed and at most 600 s old, and its `state` must equal the query `state` (constant-time comparison). Otherwise the callback rejects with `google_state_mismatch`. This blocks login CSRF.
   - Each state completes at most once per process (review m1). A replayed cookie and state never reach the token endpoint. The store holds only server-signed states, and when full it evicts the oldest entries.
   - A malformed query, such as more than 10 fields, is a clean `google_state_mismatch` (review m2).
   - A Google `error` parameter redirects with `google_cancelled`.
3. **Exchange:** a POST to `https://oauth2.googleapis.com/token` with `client_id`, `client_secret`, `code`, `code_verifier`, `redirect_uri` and `grant_type=authorization_code`.
   - TLS with default certificate verification and a 10 s timeout.
   - The response is capped at 64 KiB.
   - Any non-200, malformed body, network failure or HTTP protocol error gives `google_exchange_failed`.
   - Proxy environment variables are ignored, and redirects are never followed.
4. **ID token:** it comes straight from Google's token endpoint over TLS, so per OIDC Core §3.1.3.7 TLS stands in for signature verification. The payload must satisfy all of these, or the callback fails with `google_token_invalid`:
   - `iss` is `https://accounts.google.com` or `accounts.google.com`;
   - `aud` equals the client id, or is a list containing it with `azp` equal to it;
   - `azp`, when present, equals the client id;
   - `exp` is still valid with 60 s leeway;
   - `iat` is no more than 300 s in the future;
   - `nonce` equals the cookie nonce;
   - `sub` is 1–255 visible ASCII characters.
5. **Account:** calls `sign_in_with_verified_identity('google', sub, ...)`.
   - `email_verified` counts only when it is the JSON boolean `true`.
   - An email that fails normalization is dropped (stored as no email, unverified). It does not fail the sign-in.
   - The display name is taken from `name`, then the email local part, then `Google user`. Control characters are removed, whitespace is collapsed, and the name is truncated to 80 characters.
   - It sets the account cookie and redirects to `/`.
   - Phase 1 I8 still holds: there is never any linking by email.
   - The callback is a cross-site navigation, so the Strict account cookie does not reach it. An account session already open in that browser therefore stays valid until it expires or is logged out. It is not revoked on Google sign-in (re-review NIT-1).
   - The redirect to `/` does not carry the Strict cookie either. The SPA must call `/api/auth/session` after it loads, and that same-origin fetch does carry the cookie.
6. **Disabled:** when Google is not configured, start redirects with `google_unavailable`.

Error redirects carry only a fixed code from `{google_unavailable, google_cancelled, google_state_mismatch, google_exchange_failed, google_token_invalid, rate_limited, signin_failed}`. They never carry a provider message, so there is no reflected content and no open redirect.

## 9. Logging

`redact_log_string` also redacts:
- `settletable_account=` and `settletable_oauth=` cookie values;
- the `code` and `state` query parameters;
- `password`, `current_password` and `new_password` JSON fields.

## 10. Out of scope

- Login and sign-up UI, and the My Meals list (next slices).
- Email verification and password reset.
- Account deletion and linking a second provider.
- The admin recovery CLI.
- The dev-only login provider (roadmap §11.2): Google already accepts the `localhost:8765` redirect.
- Deploying or enabling the feature in production; the owner does this after the UI exists.

## 11. Acceptance tests

New: `tests/test_account_routes.py` (functional) and `tests/test_account_routes_adversarial.py`. They cover:
- **Disabled mode:** auth routes are `404`; the account cookie is ignored on meal routes; the guest snapshot is unchanged.
- **Password routes:** register, login, session, logout, logout-all and password change; cookie attributes; no token in any body; error statuses; per-IP `429` with `Retry-After`; CSRF (missing action header, foreign Origin).
- **Resolution matrix:** each case of §6, including `409` on conflicting seats, plus bearer bypass and rotate staying guest-only.
- **Linking:** explicit associate clears the guest cookie; automatic linking on invitation redeem, join claim and organizer claim; a failed link keeps the redemption; signed-in public creation binds the organizer.
- **Google:**
  - the start redirect parameters and the PKCE S256 challenge;
  - state mismatch, missing or expired cookie, and the `error` parameter;
  - exchange failure;
  - every ID-token claim check (`iss`, `aud`, `azp`, `exp`, `iat`, `nonce`, `sub`);
  - `email_verified` given as a string;
  - success creates the account, and a second sign-in reuses it;
  - the client secret appears in no response, log or `repr`.
- **Logs:** the token, code and state are redacted.
- **Regression:** the full existing suite stays green, and `calculation.py` is unchanged.
