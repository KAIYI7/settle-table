# One payment, counted once

**Status**: Implemented
**Risk class**: HIGH (changes when money is counted)
**Schema change**: none

## Problem

A payment can reach the ledger in two ways: someone reports it and it is confirmed, or the organizer
records it directly. Neither looked at the other. If Bob owes RM 20, reports RM 10, and the organizer
also records that RM 10, confirming the report counted RM 20. The total limits hide this for full
payments, but not for part payments. Restaurant payments had the same gap: the only limit was the bill
total.

## Rule

Whoever makes a payment count must say that it is a **separate payment** if another one is already
there for the same people. Otherwise the server refuses with `possible_double_count` (409) and changes
nothing.

| Action | Asks when there is |
| --- | --- |
| Organizer records a payment directly | a counted payment, or a report still waiting |
| Someone confirms a report | a counted payment |

- "The same people" means the same sender and receiver, or the same payer of the restaurant bill.
- Reversed payments and declined or cancelled reports are ignored.
- The answer is `separate_payment: true` on `RecordTransfer`, `ConfirmTransfer`, `RecordContribution`
  and `ConfirmContribution`. It lifts this rule only; every other limit still applies.
- The answer is kept in the stored request. It is left out when it is not given, so requests saved by
  older versions still match when they are sent again.

## Why this way

- **Ask, do not guess.** The app cannot tell a duplicate from a second real payment, so a person decides.
- **Any amount.** Typing RM 9.90 for a reported RM 10 is still the same money, so equal amounts are not
  required.
- **Any route.** Recording or reporting the same payment twice is the same mistake, so it is also asked about.
- **Ask each person who counts money.** The organizer's answer does not speak for the person who was paid.
- **Reporting is never blocked.** A report counts nothing. The form only shows what is already counted.
- **At the same time.** Every request carries the meal's revision and runs in one write transaction, so of
  two made from the same screen one wins and the other gets `revision_conflict`. The answer therefore always
  belongs to the list the person saw.

Considered and not chosen: refusing a direct record while a report waits (a second real payment would
have to wait for someone else), and closing the report automatically when an equal amount is recorded
(guesses, and hides it from the person who was paid).

## On screen

- A dialog, "Is this a separate payment?", lists what is already counted or waiting. Cancel changes nothing.
- A warning above the waiting reports, and in the report forms, says what is already counted.
- A report for more than is left to pay cannot be confirmed. The page says so and how to remove it, instead of
  asking a question whose OK the server would refuse.
- "I've Sent Payment" becomes "RM X reported. Waiting for NAME." while that report waits.
  "Report Reimbursement" stays for another payment.

## Limits

- A payment recorded for the **wrong** person is not linked to a report for the right one.
- Payments already stored are never changed. A meal from before this rule can already hold a double count,
  and the app cannot point it out, since two real payments look the same. The organizer can check the
  ledger and reverse one. A report already waiting in such a meal is asked about when it is confirmed.
- Until a page opened before the update is reloaded, it shows the error code instead of the question.
