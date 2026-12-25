# Counting TNG payments between friends

**Status**: Implemented, off by default, not deployed
**Risk class**: HIGH (sits next to the actions that count money; access per person)
**Schema change**: one table, `payment_watches`. No money table changes.
**Replaces**: exact amounts (PR #100) and closing the last 1 to 9 sen (PR #101), which are removed.

## Problem

Bob and Cara each owe Alice RM 20.00. A TNG notification shows an amount, not a name, so SettleTable gave each
of them a slightly smaller amount. Alice then received less than she was owed. That is unfair to
the person who paid the bill.

## What it does

1. Everyone pays the full share.
2. Before that, Alice presses **Start watching TNG**. The bridge counts the payments of each amount that
   her phone sees in the next 24 hours.
3. Alice sees "2 of 3 payments of RM 20.00 seen. Bob and Cara reported paying."
4. She checks the names in TNG and confirms each payment, as always.

## Acceptance

- A count never writes money, never carries a name, and is never shown to a diner.
- A name is suggested only when one person owes the amount and nothing of that amount was confirmed since the start.
  After Cara's payment is confirmed, the count must not point at Bob.
- One-tap confirm needs a fresh count, a payment left to check, no waiting report from that person and no other meal
  with the same amount. It asks for the name in TNG.
- A lost answer never makes a second watch. A new round is always the organizer's decision.
- Off by default, and never on a public or shared site: the phone belongs to one organizer.
- With the mode off, pages and answers are as before.

Contract, numbers and limits: [`docs/checkout-demo.md`](../../docs/checkout-demo.md), "Payback mode".

## Alternatives not taken

| Option | Why not |
| --- | --- |
| Deduct 1 to 9 sen | The receiver loses money |
| Mix of 1 sen up and down | Odd amounts to type, and a typed plain amount suggests the wrong person |
| No detection | Works, and stays available: the normal flow is unchanged |
