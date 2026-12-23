# Password reset by email

The owner approved planning and building this on 2026-12-23. Risk class: **HIGH** (authentication,
sessions, persistence, a new outside service that receives email addresses).

## Problem

Someone who forgets their password cannot get back into their account. There is no reset, in the app
or on the host. Google accounts are not affected.

## Decisions

- **Emailed link.** It proves the person reads that mailbox, and needs no staff step.
- **Plain SMTP** (`smtplib`, no new package), so the email company can change without a code change.
  Defaults are for Resend: free plan 3,000 emails a month and 100 a day, click tracking off by default
  (checked 2026-12-23). Cloudflare Email Sending needs a paid plan for any recipient. Brevo's free plan
  sends more a day, but removing its branding is a paid feature.
- **Off until configured.** Without `SETTLETABLE_SMTP_PASSWORD` nothing changes: no link on the
  sign-in page, and the routes answer 404.

## Rules

- **R1 Same answer for everyone.** Asking for a link returns the same `200` whether or not the
  address has an account, and in the same time: the lookup, the token and the email all happen on a
  background thread after the answer. Only a malformed address differs (`400 invalid_email`).
- **R2 Token.** 43 characters from `secrets.token_urlsafe(32)`. Only
  `SHA-256("settletable-password-reset-v1\0" + token)` is stored. Never in logs, errors or `repr`.
- **R3 Short life, one use.** Valid for 30 minutes. A token records the password `version` it was made
  for, and works only while that is still the version. So using one link, or changing the password in
  the account page, ends every other link for that account, in the same transaction.
  Asking again does not end an earlier link, because emails can arrive out of order.
- **R4 The link** is `{server origin}/#/reset-password?token=…`. It comes from configuration, never from
  the request's `Host`. The part after `#` is not sent to the server, so it is in no access log,
  Cloudflare log or `Referer`. The page removes it from the address bar at once. Opening the link
  changes nothing, so mail scanners cannot use it up.
- **R5 After a reset:** every session of the account ends, on every device; the sign-in lock for that
  email is cleared; the person is **not** signed in and signs in with the new password. A notice
  email says the password changed. Meals saved to the account are untouched.
- **R6 Only password accounts.** An address that is only on a Google account gets no email. The page
  tells people to use Google if that is how they signed up. No account is created or linked, and the
  email is not marked verified (that would interact with ADR 0001 rule 4; separate decision).
- **R7 Limits.** Per network: 5 requests an hour and 10 attempts to set a password per 15 minutes.
  Per account: 3 links an hour and 5 a day. Overall: 40 links a day, so links plus notices stay under
  the free plan's 100 emails. Over a limit, nothing is sent and the answer is still R1's.
  The last three are counted in the database, so a restart does not reset them.
- **R8 Hashing budget.** A bad link is refused before any scrypt work or budget is spent.
- **R9 Email content.** Plain text, no name or other text the account holder typed: anyone can sign
  up with someone else's address, and must not be able to send them words of their choice.
- **R10 Transport.** TLS with certificate checks always (implicit on 465/2465, otherwise STARTTLS is
  required). No plaintext option. Failures are logged by error type only, never with an address.
- **R11 Failure.** One retry after a connection problem. If that fails too the link is lost and the
  person can ask again. A full queue answers `503 busy` whatever the address.

Accepted limits: the queue is in memory, so a restart loses waiting emails; someone can use up the
40 daily links by registering many accounts, which delays resets for a day but opens nothing.
Someone who knows an address can use up its 3 links an hour and 5 a day; the links go to its owner,
who can use any of them. Flooding the queue shows whether an address has an account, because only
real accounts take time to email; sign-up already says so (`account_exists`). The 10-second timeout
is for each reply, so a misbehaving email server can hold the one worker for longer.

## Storage

`account_password_resets(verifier PK, account_id FK, password_version, created_at, expires_at)`.
Rows older than a day are pruned when a new one is written. `delete-account` already clears every
table that has an `account_id`. An older image ignores the table, so rolling back is safe.

Audit events: `password_reset_requested` (a link was issued) and `password_reset`.

## API

| Route | Body | Result |
| --- | --- | --- |
| `POST /api/auth/password-reset/request` | `email` | `200 {"ok": true}` |
| `POST /api/auth/password-reset/complete` | `token`, `new_password` | `200 {"ok": true}`, or `400 invalid_reset_link` whatever the reason |

Same CSRF rules as the other account routes. `GET /api/public-config` gains
`password_reset_enabled: true` when it is on.

## Settings

| Variable | Default |
| --- | --- |
| `SETTLETABLE_SMTP_PASSWORD` | none: feature off |
| `SETTLETABLE_SMTP_HOST` / `_PORT` / `_USERNAME` | `smtp.resend.com` / `465` / `resend` |
| `SETTLETABLE_MAIL_FROM` | `no-reply@` + the site's host name |

A malformed setting stops the app at start-up, like the Google settings. They are ignored while
accounts are off.

## Screens

- `#/forgot-password`: one email field, then "Check your email". Linked from sign-in and from Change
  password.
- `#/reset-password`: new password twice, then sign-in with a confirmation. A dead link explains
  itself and offers a new one.

## Out of scope

Checking emails at sign-up, linking Google and password accounts, changing an account's email, and
a notice when the password is changed from the account page.
