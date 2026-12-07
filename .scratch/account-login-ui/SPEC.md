# SPEC — Account sign-in and sign-up UI (roadmap Phase 2 UI slice)

Status: ready-for-agent · Risk: HIGH (authentication UI, session handling, one transport field)

## 1. Objective

Give people a way to use the merged account routes (PR #71) from the single-page app:
- create an account with email and password;
- sign in with email and password or with Google;
- see who is signed in, sign out, sign out everywhere and change the password;
- save a guest meal seat to the account;
- recover from a seat conflict between the account and the guest cookie.

My Meals (`GET /api/my-meals`, `#/my-meals`) stays in roadmap Phase 3 and is out of scope.

## 2. Off by default

Everything in this slice appears only when `/api/public-config` reports `accounts_enabled: true`. With accounts off:
- the header, welcome page, meal page and landings render exactly as before;
- the SPA never calls `/api/auth/*`;
- `#/signin`, `#/signup` and `#/account` fall through to the home page.

## 3. Boot

1. Load `/api/public-config` once, before the first route renders. The welcome page reuses the cached result.
2. When accounts are on, call `GET /api/auth/session` and store `{signed_in, account, google_enabled}` in `state.account`.
   - This must happen after load because the `SameSite=Strict` account cookie is not sent on the navigation that returns from Google. Same-origin `fetch` does send it.
3. Render the header account control, then route. Both reads time out after 5 s and fall back (accounts off / signed out), so a hung request never blocks the first render.

**Pending Google sign-in.** Before navigating to `/api/auth/google/start`, the SPA records the intended return hash under the `sessionStorage` key `settletable_signin_next`.
- On the next boot, the marker is consumed once.
- When the session is signed in and the hash is the plain home route, the SPA shows "Signed in as <name>" and navigates to the stored hash.
- Stored and query `next` values are accepted only when they match `#/`, `#/meal/<id>`, `#/invite/<token>`, `#/claim/<token>` or `#/join/<id>`, where ids and tokens use `[A-Za-z0-9_-]`. This blocks open redirects.

## 4. Routes

| Hash | View |
| --- | --- |
| `#/signin[?error=<code>][&next=<hash>]` | Sign-in: Google button (when enabled), "or" divider, email + password form, link to sign-up |
| `#/signup[?next=<hash>]` | Sign-up: Google button, display name + email + password form, link to sign-in |
| `#/account` | Account: name, email, sign-in methods, change password (password accounts), sign out, sign out everywhere |

- When already signed in, `#/signin` and `#/signup` go to `#/account`.
- When signed out, `#/account` goes to `#/signin`.
- After reading `error`, the hash is replaced with the clean route, so a refresh does not show the error again.

## 5. Copy for errors

**Google redirect codes** (`#/signin?error=`):

| Code | Message |
| --- | --- |
| `google_unavailable` | Google sign-in isn't available right now. Use your email and password instead. |
| `google_cancelled` | Google sign-in was cancelled. Nothing was changed. |
| `google_state_mismatch` | That sign-in attempt expired or was started in another tab. Start again. |
| `google_exchange_failed` | We couldn't reach Google to finish signing in. Try again. |
| `google_token_invalid` | Google's reply couldn't be verified. Try again. |
| `rate_limited` | Too many sign-in attempts from this network. Wait a few minutes and try again. |
| `signin_failed` | Sign-in couldn't be completed. Try again, or use your email and password. |

An unknown code shows the generic `signin_failed` copy. The raw code is never displayed.

**API error codes:**

| Code | Message |
| --- | --- |
| `invalid_credentials` | That email and password don't match an account. |
| `account_exists` | An account with this email already exists. Offers Sign in instead. |
| `weak_password` | Use at least 12 characters, avoid common passwords and don't base it on your email. |
| `invalid_email` | Enter a valid email address. |
| `invalid_password` | Password can't be empty or longer than 128 characters. |
| `invalid_input` | Check the form and try again. |
| `login_throttled` | Too many attempts for this account. Wait a few minutes. |
| `rate_limit_exceeded` | Too many attempts from this network. Try again in N minutes. Uses `retry_after`. |
| `busy` (503) | The server is busy. Try again in a moment. |
| `no_password` | This account signs in with Google, so it has no password to change. |
| `invalid_session` | Your sign-in expired. Sign in again. |

Field errors appear inline under the form (`role="alert"`) and are not sent to the toast.

## 6. Header

`index.html` gets `<div id="header-account">` after `#header-user-status`.
- Signed out: a "Sign in" link to `#/signin`.
- Signed in: a link to `#/account` showing the first letter of the display name in a 36px circle. On wide screens the name follows, truncated. The link is at least 44px.
- Below 640px, while a meal header is shown, the account control is hidden. The meal header already fills 320px, and the account control is on every other screen.

## 7. Meal page

The snapshot gains `account_seat: bool` only when a signed-in account cookie took part in resolution (accounts on, no bearer header):
- `true` means the request acted through the account's seat;
- `false` means it acted through the guest cookie.

The field is absent otherwise, so responses with accounts off are unchanged.

When `state.account.signed_in` and `snap.account_seat === false`, the meal page shows a save card under the room status:
- Copy: "You're in this meal as a guest on this browser. Save it to your account to open it after signing in on any device."
- "Save to my account" posts `/api/meals/{id}/associate-account` with `{}`. On success it shows "Saved to your account" and refreshes the snapshot, which now reports `account_seat: true` and drops the card.
- `membership_conflict` shows: "This seat is already saved to a different account, or your account holds another seat in this meal."
- `invalid_session` re-reads `/api/auth/session` and hides the card when signed out.

**No redundant guest cookie (review M1).** When a signed-in person redeems an invitation, claims a join request or organizer seat, bootstraps or public-creates a meal, and the new seat links to the account, the response clears the guest cookie instead of setting it (as `associate-account` already did). Signing out of the account then ends access to that meal on the browser. A failed link keeps the guest cookie, so the redemption is never lost. `account_seat` is present whenever an account cookie was presented (also `false` for a revoked one); the SPA shows the save card only while signed in.

**Leave Room** on an account seat does not call `/api/session/clear`. That call would not remove access and would only clear an unrelated guest cookie. It returns home with "You left <meal>. It stays saved to your account." The guest-seat behaviour is unchanged.

## 8. Seat conflict (409 `conflicting_credentials`)

From `loadMeal`, polling or a mutation, polling stops and the page shows a recovery card:
- Explanation: this browser holds two different seats for this meal, one in the signed-in account and one from a guest link.
- "Use my account's seat" posts `/api/session/clear` and reloads the meal.
- "Use the guest seat (sign out)" posts `/api/auth/logout`, refreshes the account state and reloads the meal.
- "Back to Home" is also offered.

## 9. Landings

On the invite, organizer-claim and join landings, when accounts are on:
- Signed out: a line "Have an account? Sign in first and this meal is saved to it." links to `#/signin?next=<current landing hash>`.
- Signed in: "Signed in as <name>. This meal will be saved to your account."

## 10. Craft

- Use the existing tokens, `.card`, `.form-group` and `.btn`. Add `input[type="email"]` to the input rule.
- Autocomplete: `email`, `current-password`, `new-password`, `name`. Show/hide password toggle with `aria-pressed`. Visible focus rings.
- Disable the submit button and show a pending label while a request is in flight. Focus the first invalid field on error.
- The Google button follows Google's brand guidance: neutral surface, the multicolour "G" mark as inline SVG, "Continue with Google".
- No horizontal overflow from 320px to 430px; touch targets at least 44px.

## 11. Acceptance

**Python transport tests:**
- `account_seat` is true for an account seat and false for a guest seat with a signed-in cookie;
- it is absent with no account cookie and with accounts off;
- bearer requests never carry it.

**Browser E2E** (`tools/verify_account_login_flow.mjs`, accounts on, fake Google not needed):
1. Accounts-off server: no sign-in link, `/api/auth/*` never called.
2. Sign-up renders, a weak password error shows inline, sign-up succeeds and the header shows the account.
3. Sign out, then sign in with a wrong password (inline error) and with the right password.
4. `#/signin?error=google_cancelled` shows the mapped copy and cleans the hash.
5. Create a meal as a guest, sign in, open the meal, see the save card, save it; the card disappears and the snapshot reports `account_seat: true`.
6. Conflict: an account seat plus a different guest seat in the same meal shows the conflict card; "Use my account's seat" resolves it.
7. Change password, sign out everywhere.
8. Mobile 320px and 390px: no horizontal overflow on sign-in, sign-up, account and meal pages; controls at least 44px.

The full Python suite passes; the existing browser tests stay green.

## 12. Out of scope

- My Meals.
- Account deletion and email verification mail.
- Password reset by email.
- Passkeys.
- Enabling accounts in production, which needs the owner's go-ahead and the Google secret in `.env`.
