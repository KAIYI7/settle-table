# Exact amounts and TNG detection next to "Confirm Received"

**Status**: Implemented, off by default, not deployed
**Risk class**: HIGH (sits next to the actions that count money; access to amounts per person)
**Schema change**: none. Rows go into the existing `checkout_demos` and `checkout_demo_offsets`.

## Problem

Two features stood side by side. A diner could pay the organizer with their QR code and report it. The
organizer could separately ask the experimental bridge to watch for a TNG notification, in cards of its
own, and confirm there without changing the bill. The bridge only matches a notification that comes
after its checkout exists, so asking after "I've Sent Payment" is too late.

## What it does

1. Bob owes Alice, the organizer, RM 20.00. Before paying he presses **Get my exact amount**.
2. SettleTable reserves an amount no one else in the meal has, for example RM 19.99, and asks the bridge
   to watch for it. Bob sees the amount only after the bridge has confirmed it.
3. Bob pays in his own wallet app and presses **I've Sent Payment**.
4. Alice sees "TNG notification seen for RM 19.99. Unverified" next to **Confirm Received**, checks the
   name in TNG, and confirms once, in SettleTable.

## Rules

- A notification never confirms anything. Only a person's button does, with the existing commands.
- An ambiguous match gets no confirm button, and neither does an expired review: it does not say whether
  the match was clean.
- The start needs a final, fully funded bill, the organizer as the only person owed, a current suggested
  transfer from this diner, no earlier checkout of this diner and no waiting report. One rule serves the
  diner's start, the organizer's **Set exact amount** and its offers.
- No amount is given out twice in a meal, also not after it expired: someone may still pay it late. The full
  share of every other diner who owes is left out too, and so are this diner's own confirmed amounts: the
  same number again would look already counted, and its notification would not be shown.
- A diner gets only their own amount, never a detection status. "Seen" is too easily read as "paid".
- Access is checked again after the bridge answered, before the amount is given.
- Off, nothing changes: the setting is `SETTLETABLE_CHECKOUT_DEMO_PAYBACK`.

## Why this way

- **The diner starts it.** Only they know when they are about to pay.
- **Reduce, never add.** Nobody pays more than their share. The last 1 to 9 sen can stay open; closing them
  is separate, later work.
- **Status reads do not redraw the page unless something changed**, because now a diner can cause them while
  the organizer types.

Details, texts and limits: [docs/checkout-demo.md](../../docs/checkout-demo.md#payback-mode).
