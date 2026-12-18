# Transfer screenshot for a reported reimbursement

Asked for by the owner, who agreed to this design on 2026-12-17.
Risk class: HIGH (new personal data, authorization, persistence).

## Problem

Bob taps "I've Sent Payment". Alice then has to find that transfer in her bank or e-wallet before
she confirms it. A screenshot with the time and reference number makes it easier to find.

## Rules

- **T1 Optional.** Reporting without an image works exactly as before. A report has at most one
  image. The sender can attach it while reporting, or add, replace or remove it while the report is
  pending.
- **T2 Not proof.** It is called "Transfer screenshot", never "proof of payment". It changes no
  balance and no status. Beside **Confirm Received** the app always says: "Check your bank or
  e-wallet before confirming."
- **T3 Who reads.** Only the sender and the receiver of that report, and only while it is pending.
  The organizer gets no extra access. Nobody else is told that an image exists.
- **T4 Who writes.** Only the sender of that report, from their credential, while it is pending.
- **T5 Deleted with the answer.** The image is deleted in the transaction that confirms, declines
  (receiver or organizer) or cancels the report. A database trigger on `pending_transfers` does it,
  so every path is covered, including a future one and an older app version on the same database.
- **T6 Seat changes hands.** Anything that gives the sender's or the receiver's seat a new holder
  deletes the images of that seat's pending reports: redeeming an invitation, claiming a join
  request, organizer recovery, revoking a session or membership, and the host's `link-organizer`.
  A new person in either seat never sees a picture that was meant for someone else. The report
  stays, and the sender is told that they can add the image again. Session rotation keeps it, and
  so does linking your own seat to your account, because the holder is the same.
- **T7 What.** PNG, JPEG or WebP, at most 512 KiB and 4096 px a side. No PDF.
- **T8 Not shared onward.** Notion exports and the app's own logs never contain it, nor whether
  there is one. A web access log, where one is kept, shows only the request path and status.
  It is not kept on the phone for offline use either (offline-support F4): the bill saved there has no
  trace of it, the service worker never handles `/api/`, and the image is sent `no-store`.
- **T9 Erasure.** `delete-meal` already covers every table with a `meal_id`. `remove-diner` deletes
  the images of the pending reports that the person sent or is to receive, and the dry run says how
  many. Both, because a picture sent to them can show their name and account number.

## Storage

A new table `transfer_screenshots`, one row per report, with the image in the row. It is not a
column of `pending_transfers`, whose triggers forbid changes, and not a field of the
`ReportTransfer` command, because command bodies are kept forever.

- **Growth.** Replacing overwrites the row. A sender can have images on at most 10 pending reports
  in a meal, and a meal at most 30 (about 15 MiB), so many tiny reports cannot fill the disk. SQLite
  reuses the freed pages.
- **Deleted bytes.** Every app connection uses `secure_delete`, so freed pages in the main file are
  overwritten. As with payment details, a copy can stay in the write-ahead log until a checkpoint
  reuses it, and in backups.
- **Older databases** gain the table and the trigger at startup. `remove-diner` also works on a
  database that has no such table.
- **Rolling back.** An older app ignores the table, but the trigger still deletes answered images.
  It does not know T6, and it deletes without `secure_delete`, so the runbook says to empty the table
  and compact before going forward again.

## API

Same credential, CSRF and account-seat resolution as the other meal routes. All three use
`/api/meals/{id}/transfer-screenshots/{report}`.

| Method | Body | Result |
| --- | --- | --- |
| `POST` | JSON `content_type`, `data` (base64) | adds or replaces the image |
| `DELETE` | none | removes it; no error when there is none |
| `GET` | none | the image, `no-store`, `nosniff` |

- A 512 KiB image in base64 fits the existing 1 MiB JSON body limit.
- A refusal is `404 transfer_screenshot_not_found`, the same for a report that does not exist, has
  no image, is answered, or belongs to others. Only the sender learns more: adding an image to
  their own answered report is `409 invalid_report_status`.
- The snapshot gains `transfer_screenshots`: `report_id`, `version` and `updated_at` for the rows
  this reader may open. Saving does not change the meal revision, so it cannot make someone else's
  confirmation conflict; the client compares the field.
- Attaching while reporting is two requests: the report, then the image. If the second fails, the
  report still stands, and the app keeps the image ready to try again.

## Screen

- The report form has "Transfer screenshot (optional)" with a preview, so the sender can check that
  the reference number is readable, and the advice to crop out any balance.
- An image is never carried to another recipient: choosing someone else in the form, or the chosen
  person no longer being owed money, drops it.
- The form lives in page state. A poll that redraws the card no longer empties it. If the chosen
  recipient is no longer owed money, the form asks again instead of picking someone else. Starting
  a report to another person drops the image.
- Under the pending list, the sender sees Add, or View, Replace and Remove. The receiver sees View.
- The viewer shows the image at full width and scrolls, because bank screenshots are tall. It can
  be opened at full size. If the image is changed or removed while someone looks, the viewer closes.
- The browser redraws the image on a canvas before sending. This drops metadata such as location.
  It tries the original size first and lowers JPEG quality before it makes the image smaller, so
  small text stays readable.

## Accepted limits

- The server does not re-encode. Someone who bypasses the app can upload an image that still has
  their own metadata.
- The receiver can keep a copy of what they have seen. An image already open on a phone that loses its
  signal stays on that screen until the app gets through again or the page is closed or reloaded. One
  opened with "Open full size" stays in its own tab until that tab is closed or reloaded.
- A report that nobody ever answers keeps its image until the sender removes it or the meal is
  deleted.
- The app cannot see every hand-over. When a seat changes hands after the sender chose an image but
  before it was attached, the image reaches the new holder. The app drops prepared images when an
  attached one disappears, and its message asks the sender to check before adding it again.

## Out of scope

Reading the amount from the image, PDF receipts, and images for "I Paid the Restaurant".
