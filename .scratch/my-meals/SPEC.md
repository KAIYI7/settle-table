# SPEC — My Meals dashboard and membership discovery (roadmap Phase 3)

Status: ready-for-agent · Risk: HIGH (authorization; lists private meal data per account)

Roadmap: `docs/plans/ACCOUNT_IDENTITY_AND_MY_MEALS.md` §12 Phase 3. Builds on PR #70 (authority), PR #71 (routes) and PR #72 (sign-in UI, `.scratch/account-login-ui/SPEC.md`).

## 1. Objective

A signed-in person sees every meal saved to their account in one place, can open any of them in one click, and can switch between meals without signing in again or hitting a 401.

## 2. Off by default

Only when `SETTLETABLE_ACCOUNTS_ENABLED=1` (the SPA sees `accounts_enabled: true` in `/api/public-config`). With accounts off:
- `GET /api/my-meals` returns `404 not_found`, the same as any unknown route, and never reads the account cookie;
- `#/my-meals` falls through to the home page, and the SPA never calls `/api/my-meals`;
- the header, meal page and welcome page render exactly as before.

## 3. `GET /api/my-meals`

### 3.1 Authorization

| Request | Response |
| --- | --- |
| Accounts off | `404 not_found` |
| `Authorization: Bearer …` header present (with or without account cookie) | `401 invalid_session`. Bearer requests stay guest-only, as on every other account route. |
| No account cookie | `401 invalid_session` |
| Account cookie unknown, expired, revoked, malformed, or account not `active` | `401 invalid_session` and `Set-Cookie` clearing the account cookie (same as `/api/auth/session`) |
| Valid account session | `200` with the list below |
| Any method other than GET | `404 not_found` |

Invariants:
- **M1 — own memberships only.** The account id comes only from the session verifier, inside the same read transaction as the membership query. There is no request parameter (path, query or body) that names an account or a meal; query strings are ignored.
- **M2 — live seats only.** A meal is listed only when its membership row has `revoked = 0` and the bound participant has `active = 1`. These are exactly the seats `Authority._authenticate` accepts, so every listed meal opens with the account cookie alone. A seat the organizer removed, or a membership revoked by a seat re-key, disappears from the list.
- **M3 — role from participants.** `is_organizer` comes from `participants.organizer`, never from the membership row.
- **M4 — no secrets.** The response holds no credentials, tokens, verifiers, invitation or claim links, other diners' financial details, or account ids.
- **M5 — guest cookies untouched.** The route neither reads nor changes the guest `settletable_session` cookie.
- **M6 — bounded.** At most 100 meals, newest first; `truncated: true` when more exist. One read transaction (`BEGIN`), no writes.

### 3.2 Response

```json
{
  "ok": true,
  "truncated": false,
  "meals": [
    {
      "meal_id": "friday-hotpot-a8f2k9b4c1",
      "participant_id": "D1",
      "participant_name": "Bob",
      "is_organizer": false,
      "organizer_name": "Alice",
      "people_count": 4,
      "created_at": 1765080000.0,
      "saved_at": 1765080300.0,
      "status": "settling",
      "receipt_total_sen": 18450,
      "money": {"share_sen": 4620, "paid_sen": 0, "outstanding_sen": -4620}
    }
  ]
}
```

- `participant_name`: the person's own name in that meal. `organizer_name`: the active organizer's name.
- `people_count`: active participants.
- `created_at`: when the meal was created (first organizer claim, issued in the bootstrap transaction), or `null` if unknown. `saved_at`: when this seat was saved to the account.
- `status`:
  - `setup`: no receipt yet;
  - `splitting`: receipt entered, not finalized;
  - `settling`: finalized, the meal is not settled;
  - `settled`: finalized and settled (no unfunded amount and every outstanding balance is zero, as `compute_settlement().is_settled`).
  - `unavailable`: the meal's figures could not be computed (malformed state). It is listed without `money`, so one bad meal never hides the others.
- `receipt_total_sen`: the receipt total, or `null` before a receipt.
- `money`: only when finalized, else `null`. Your own figures only:
  - `share_sen`: your consumption from the finalized calculation;
  - `paid_sen`: your active (not reversed) contributions to the restaurant bill;
  - `outstanding_sen`: `paid − share + confirmed sent − confirmed received`, the same formula as `compute_settlement`. Positive: others owe you. Negative: you owe.
- Order: `created_at` descending (`saved_at` when unknown), then `meal_id`.

The figures must match what the meal page shows for the same person (`snapshot.settlement`); a test cross-checks them.

## 4. SPA

### 4.1 Route `#/my-meals`

- Accounts on and signed in: render the dashboard.
- Accounts on and signed out: go to `#/signin?next=%23%2Fmy-meals`. `#/my-meals` joins the safe `next` allow-list.
- Accounts off: home page.
- Loading shows a spinner card. A 401 refreshes `/api/auth/session` and sends the person to sign-in with "Your sign-in expired. Sign in again." Any other error shows a retry card.

### 4.2 Layout (Operate mode: scannable, quiet, the existing tokens)

- Heading "My meals" with a one-line description: "Meals saved to <name>. Open one to pick up where you left off."
- Two sections:
  - **Active** (`setup`, `splitting`, `settling`).
  - **Past** (`settled`).
  
  Each section is shown only when it has meals.
- Each meal is one row (`<li>`) in a list, not a grid of cards. The whole row is one link to `#/meal/<id>` (at least 44px, visible focus ring). It contains:
  - Title: the device's saved title for that meal (recent meals registry) when known, else the meal id made readable (drop a trailing `-<10 hex>` suffix, hyphens to spaces, first letter capitalized). Long titles wrap; nothing truncates mid-word into overflow.
  - A status label in text with a dot colour: "Waiting for receipt", "Splitting items", "Settling up", "Settled".
  - Role line: "Organizer" or "Diner as <participant_name>"; then "<n> people" and the created date.
  - When `money` is present: "Your share RM x · You paid RM y" and a balance line: "You're owed RM z", "You owe RM z" or "All square". Amounts use `formatSen` and tabular numerals.
- Empty state (no meals): "No meals saved yet." plus how meals get saved: create a meal while signed in, join from an invite while signed in, or open a meal and choose "Save to my account". A button "Go to Home" (`#/`).
- `truncated`: a note "Showing your 100 most recent meals."
- A footer link "Account settings" to `#/account`.

### 4.3 Navigation

- **Header (signed in):** a "My meals" link (`#/my-meals`, at least 44px, `aria-current="page"` on the dashboard) before the avatar chip. The chip still goes to `#/account`. Hidden with the rest of the account control under 640px on the meal page (existing rule).
- **Account page:** a "My meals" button at the top of the facts card.
- **Meal page breadcrumb:** when signed in, the breadcrumb's first link is "My meals" (`#/my-meals`) instead of "Home". This is the one-click switch on phones, where the header account control is hidden on meal pages.
- **Welcome page (signed in):** a compact line "Signed in as <name>. Open My meals" above the recent-meals card.

### 4.4 Switching meals

Opening meal A, then My meals, then meal B, then back to A uses the account seat each time. No call clears or rewrites cookies; `loadMeal` already resets per-meal view state. A guest cookie for one meal never blocks opening another (roadmap §8.3 scenario 3).

## 5. Out of scope

- Storing meal titles on the server (titles stay on the device; the list falls back to the readable id).
- Removing a meal from the account, search, sharing, admin recovery and the device/session list (Phase 4).

## 6. Acceptance

**Python (`tests/test_my_meals.py`)**
- Authority `list_account_meals`:
  - own memberships only;
  - excludes revoked memberships and inactive participants;
  - role from participants;
  - statuses across the lifecycle;
  - money matches `snapshot().settlement` for organizer and diner, including reversed contributions and confirmed transfers;
  - ordering;
  - the 100 cap with `truncated`;
  - invalid, revoked or expired sessions and a suspended account raise `invalid_session`;
  - a non-`AccountCredential` input is rejected;
  - no writes.
- Route `/api/my-meals`:
  - accounts off returns 404 even with an account cookie;
  - signed-out returns 401;
  - an invalid cookie returns 401 and clears the cookie;
  - bearer returns 401;
  - POST returns 404;
  - query parameters naming other meals or accounts are ignored;
  - two accounts never see each other's meals;
  - sign-out and sign-out-everywhere revoke access;
  - a guest-only seat (not saved) is not listed;
  - after "Save to my account" it is;
  - the response has no token-like fields;
  - the guest cookie is not touched;
  - `Cache-Control: no-store`.

**Browser (`tools/verify_my_meals_flow.mjs`, in CI)**
1. With accounts off, there is no My meals link, `#/my-meals` renders home, and `/api/my-meals` is never requested.
2. Signed out, `#/my-meals` goes to sign-in, and signing in returns to My meals.
3. Signed-in Alice sees the empty state, creates meal 1 and sees it as Organizer in Active.
4. Bob signs in on another browser context, redeems an invite to meal 1, creates meal 2, and sees both (Diner as Bob, Organizer). He switches meal 1 → My meals → meal 2 → meal 1 with no 401 and no sign-in prompt. The breadcrumb link reaches My meals.
5. After finalizing meal 1, it shows the "Settling up" status and money lines.
6. Bob's list never contains Alice's other meals.
7. Mobile 320, 375, 390 and 430px: no horizontal overflow on My meals and the account page; row links and header links are at least 44px tall.

The full Python suite and the existing browser tests stay green.
