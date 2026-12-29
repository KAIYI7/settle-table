# SPEC: Recent diners on the create-meal form

Status: ready-for-agent · Risk: HIGH (private names listed per account; one additive table)

Builds on My Meals (`.scratch/my-meals/SPEC.md`). The owner agreed to this scope on 2026-12-29.

## 1. Objective

A signed-in person who creates a meal can tap the names of people from their past meals instead of typing them. Everyone else sees no change.

**Not a friend feature.** `docs/plans/ACCOUNT_IDENTITY_AND_MY_MEALS.md` §4.2 rules out a friend graph, and this stays inside that rule: nothing is sent to anybody, nobody learns they are listed, no two accounts are connected, and the list never says whether a name has an account. Also out of scope: friend requests, saved groups, in-app invitations, user search, and matching names across spellings.

**Honest limit.** The list only knows names. "Bob" and "Bobby" are two entries, and two different people called Bob are one.

## 2. Which names

- **R1 — own live seats only.** A meal counts when the account's membership has `revoked=0` and its own participant has `active=1`, the same rule as My meals (M2). The account comes only from the session verifier, in the same transaction as the query. No request parameter names an account or a meal.
- **R2 — the others in those meals.** Active participants, without the account's own seat. A name the operator erased (`Removed diner (<id>)`, written by `erasure.py`) is not a name and is skipped.
- **R3 — only names the form accepts.** `public_creation.validate_inputs` takes at most 40 characters and no control or invisible characters, while names from other routes may have 80. A name the form would refuse is not suggested, because tapping it could only fail.
- **R4 — merging.** Names that differ only in case, Unicode form or spacing are one entry, spelled as in the newest meal.
- **R5 — order and bounds.** Most shared meals first, then the most recent meal. At most 12 names, from the 100 newest saved meals.

## 3. Hiding

- **H1 — kept per account, on the server**, so it follows the person across devices.
- **H2 — a digest, not the name.** The table `account_hidden_diners(account_id, name_digest, hidden_at)` stores a SHA-256 over the account id and the merged name (R4). The "Hidden" list shown to the person is worked out from the names in their meals. So a hidden name is never a second copy of someone's name: when a meal or a diner is deleted, the name disappears from both lists by itself. A digest of a short name can still be confirmed by guessing, so it is treated as personal data: it goes with the account, and H3 applies.
- **H3 — erasure.** `delete-account` clears the table, because it has an `account_id`. `remove-diner` and `delete-meal` also delete every hidden digest, of any account, that no longer matches a name in that account's meals. All accounts are checked because one that lost its seat to someone else can no longer be found from the meal. A name that another of the account's meals still has stays hidden.
- **H4 — bounded.** At most 200 per account. Hiding one more drops the oldest.
- **H5 — only names from the account's own meals are stored**, so a page left open after an erasure or an account switch cannot store a stray one. Hiding any other name succeeds, stores nothing and shows nothing.
- **H6 — idempotent.** Hiding twice, or bringing back a name that is not hidden, succeeds and changes nothing.

## 4. API

Only when accounts are on; otherwise `404 not_found`.

| Request | Response |
| --- | --- |
| `GET /api/recent-diners` | `200 {"ok": true, "names": [...], "hidden": [...]}` |
| `POST /api/recent-diners/hide` `{"name": "Bob"}` | the same body, after the change |
| `POST /api/recent-diners/unhide` `{"name": "Bob"}` | the same body, after the change |

- Authorization is as for `GET /api/my-meals` §3.1: Bearer or no cookie is `401`; a dead account session is `401` and clears the account cookie.
- The POST routes need the action header and a matching Origin, like every other POST. Any body other than one string `name` of 1 to 80 characters is `400 invalid_input`.
- `Cache-Control: no-store`. The body holds names only: no emails, account ids, meal ids, counts or dates. The guest cookie is neither read nor changed. `GET` never writes.

## 5. The form

- **F1 — picked names are kept beside the text box, not written into it.** This differs from the first suggestion. The box is comma-separated text with `maxlength=200`; a name may contain a comma, and setting the value from script passes `maxlength`. A pressed chip is therefore its own entry, and the submit adds the pressed names to the typed ones.
- **F2 — chips.** Under the Diners box: "People from your past meals", then one toggle button per name with `aria-pressed` and a check mark when pressed. A typed name that matches a chip (R4) presses it. Tapping a pressed chip takes the name out, from the text box as well if it was typed there.
- **F3 — limits are explained, not silent.** A tap that would pass `max_diners`, or that repeats the organizer's own name, does nothing except say why in a status line. The same two checks run before sending when a chip is picked.
- **F4 — hiding.** "Edit suggestions" switches the chips to "stop suggesting" buttons and shows the hidden names as "suggest again" buttons; "Done" switches back. Hiding a name also takes it out of this meal if its chip was picked, and the status line says so; a name typed in the box stays there. Quick taps are saved one after another; a failed one is named even when later ones succeed, and a late answer leaves the focus where the person has moved it. Focus never falls to the top of the page.
- **F5 — never in the way.** The form renders first; the request starts afterwards with a 5 second limit. No answer, an error or an empty list leaves the form as it is today, without a message. If every name is hidden, only "Edit suggestions" shows.
- **F6 — late answers are dropped** when the person has left or re-rendered the page, signed out, or switched account in that tab.
- **F7 — not kept.** Names are only in memory while the form is open. The service worker answers only for the page shell and its three files, so it never stores them.
- **F8 — access.** Names are escaped. Buttons are at least 44px high, work with the keyboard and show focus. Long names wrap; no sideways scroll at 320px.
- Guests, accounts off, and hosts with meal creation off: no request, no change.

## 6. Privacy page

Says that a signed-in person is offered names from their own saved meals, and that hiding one stores a scrambled form of it with the account.

## 7. Acceptance

- `tests/test_recent_diners.py`: R1–R5, H1–H6, the authorization table, CSRF, isolation between two accounts, and that every suggested name passes the create form's own check.
- `tests/test_erasure.py`: the fixture fills the new table; account deletion clears it; H3 for `remove-diner` and `delete-meal`; a database from before the table still works.
- `tools/verify_recent_diners_flow.mjs`, in CI: guest and accounts-off pages unchanged; pick, unpick, typed match, comma name, limits, create with picked names; hide and bring back; slow, failed and late answers; hostile name; storage and caches free of names; 320px and touch targets.
