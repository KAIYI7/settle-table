# Payment details on the settle-up screen

Roadmap item 4.1. The owner asked for both the text details and a QR image (2026-12-16).
Risk class: HIGH (new personal data, authorization, persistence).

## Problem

After a bill is finalized, SettleTable says "Bob pays Alice RM 14.50", but Bob must still ask
Alice where to send it.

## Rules

- **P1 Who writes.** A participant sets, changes and removes only the details of their own seat.
  Nobody else can, including the organizer: changing someone's details would redirect their money.
  The seat always comes from the credential. The request also names the seat the page was showing,
  and a mismatch is refused (`409 seat_changed`): another tab may have moved this browser to a
  different seat. Accepted limit: an organizer controls who sits in a seat, so one who takes over a
  seat can add new details to it. They cannot read the old ones (P5).
- **P2 When.** Details can be saved only after the meal is finalized and only while the person is
  owed money (outstanding balance above zero). They can be removed at any time, and the owner
  always sees what is stored.
- **P3 Who reads.** Besides the owner, only someone whom the current suggested transfers tell to pay
  that person. This is checked in the same read transaction as the balances. The organizer gets no
  extra access. Once the reader has settled, or the suggestions change, the details disappear for
  them.
- **P4 What.** At least one of:
  - `account`: 1 to 60 printable ASCII characters with at least one letter or digit, the part that
    is copied, such as a phone or account number. It is always displayed left to right;
  - a QR image: PNG, JPEG or WebP, at most 512 KiB and 4096 px a side.
  Optional `label`: 1 to 80 characters, such as "Maybank, Alice Tan".
  Text is one line. Control, format (zero-width, direction override) and line separator characters
  are refused, so what is shown is what is copied. The browser first cleans pasted text (invisible
  marks, full-width digits, special spaces and dashes), because banking and chat apps add them.
- **P5 Seat changes hands.** Anything that gives a seat a new holder deletes its details: redeeming
  an invitation, claiming a join request, organizer recovery, and revoking a session or membership.
  A new person in the seat cannot inherit them, and a thief's details do not survive the fix. The
  cost: someone who rejoins on a new phone must add them again. Session rotation keeps them.
- **P6 Storage.** One row per seat in `payment_details`, with the image in the row. Saving is one
  transaction, so text and image cannot disagree. Backup, restore and `delete-meal` already cover
  the whole database. `remove-diner` deletes the row and reports it in the dry run.
- **P7 Not shared onward.** Notion exports and logs never contain the details. The exporter reads
  named snapshot fields, and a test pins this.
- **P8 Non-custodial.** SettleTable does not check that the details are right. The payer is told
  to check the name their banking app shows before sending.

## API

Same credential, CSRF and account-seat resolution as the other meal routes.

| Route | Body | Result |
| --- | --- | --- |
| `POST /api/meals/{id}/payment-details/{own seat}` | JSON `label`, `account`, `qr` | saves the caller's details |
| `DELETE /api/meals/{id}/payment-details/{own seat}` | none | removes them; no error when there are none |
| `GET /api/meals/{id}/payment-details/{participant}/qr` | none | the image, `no-store`, `nosniff` |

- `label` and `account` are a string or `null`. `qr` is `"keep"`, `null` (remove), or
  `{"content_type", "data"}` with base64 data.
- A 512 KiB image in base64 fits the existing 1 MiB JSON body limit.
- A refused image read is `404 payment_details_not_found` whatever the reason, so it does not say
  whether details exist.
- The snapshot gains `payment_details`: the rows this reader may see, with `participant_id`,
  `label`, `account`, `has_qr`, `qr_version` and `updated_at`. Saving does not change the meal
  revision; the client compares the field.

## Screen

- The person owed money (diner or organizer) gets a "How people pay you" section in the settlement
  card, with Add, Edit and Remove.
- The person who owes sees the details next to the amount, with Copy and Show QR code.
- The browser redraws the chosen QR image on a canvas and sends the result. This shrinks it and
  drops photo metadata such as location. The server does not re-encode.
- A poll must not wipe a half-filled form. If the browser moves to another seat, the form is dropped.
- Returning to the tab refreshes at once. If details change or disappear while a payer is looking,
  the viewer closes and they are told why. After the session ends, details are hidden. If there
  is no good answer for 10 seconds, they are marked as possibly out of date. Both change the page
  in place, so other half-filled forms survive.
- The viewer opens the QR on a white background at a size that can be scanned from another phone.

## Out of scope

Reading the QR, checking it is a DuitNow code, one-tap bank links, saving details on an account
for reuse in other meals, and the organizer entering details for a diner who has no phone.
