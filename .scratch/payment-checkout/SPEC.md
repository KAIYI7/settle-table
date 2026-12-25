# Pay with KaiPay

**Status**: Implemented, off by default
**Risk class**: HIGH (who may start a payment, a link that works like a secret, and stored state)
**Schema change**: none

Usage, configuration and the table of answers: [docs/payment-simulation.md](../../docs/payment-simulation.md#optional-pay-with-kaipay).
Wire contract: [KaiPay's payer checkout](https://github.com/KAIYI7/KaiPay/blob/58d7f64e9af773b79182bee69d802250dda53931/docs/integration-api.md#payer-checkout).

## Problem

Only the organizer could start a simulated authorization, and nobody saw a payment page. KaiPay now has one.

## Decided by the owner (2026-12-24)

- A diner may start a payment for their own share, the organizer for anyone.
- The link opens in the same tab. Nobody is sent back automatically.
- KaiPay does not add the merchant's reference to its callbacks.

## Rules

1. **Simulated only.** Nothing but `payment_simulations` changes, and there only what the simulation already stores.
2. **Off by default.** Without the variable every answer stays as it was. The new route says `checkout_disabled`,
   and only to somebody with a session for the meal.
3. **The link is a secret.** It is in one answer to one allowed caller, and in no table, log, error, `repr`, page or
   browser storage.
4. **Access is checked three times:** before storing, before the call, and after it. A session revoked while KaiPay
   answers gets no link.
5. **Coming back proves nothing.** The reference in the address only reopens a meal that this tab itself left.
6. **No payment is offered next to an unread status.** The button appears after a status read, also when the browser
   restores the old page from memory.
7. **It is a demo in the restaurant card, not the way to pay.** The button is "Pay with KaiPay (demo)" in a box of
   its own. The page offers no payment once the restaurant bill is fully paid, and offers it again if a restaurant
   payment is reversed.
8. **The simulated line is never funding.** Approved simulated payments are summed on their own line and used nowhere
   else.

## Why this way

- **A new module.** Tests pin the bytes of `payment_simulation.py`. `payment_checkout.py` reuses its reference, row
  format and checks, so the old and the new route share one row and one KaiPay payment.
- **One client object** for all calls, so the four slots, the pause after 429 and the stop after 400, 401 or 403
  count for both kinds. The request itself is written again, because the old one has a fixed path and check.
- **A lost answer stores nothing.** Asking for a link creates no payment, so unlike the old PUT there is nothing
  uncertain to remember, and it is safe to repeat.
- **An own limit before the call.** A 429 from KaiPay would stop everybody's status reads. The limit per share comes
  before the total, so one person repeating their own share cannot use up the total.
- **`NOT_SENT` can return.** Every started, unpaid share now has a row, and one failed read would have left it
  "Status unavailable" until it was paid. A row with a payment ID or a conflict is never touched.
- **"No payment has arrived yet"**, not "not paid": a Pay pressed just before can still arrive.

- **In the restaurant card** (2026-12-25). The button stood next to each share in "Final Apportionment Summary", so it
  read like the way to pay that share, and it stayed there after the restaurant was paid.
- **Hidden on the page only.** The server does not refuse a start on a paid bill. A payment there changes no money, and
  somebody may already be at KaiPay when the bill gets paid.
- **Locked until the page has left, but not for good.** If the browser is still on the old page after 20 seconds,
  because somebody pressed Stop, the status is read again and the button comes back. A second start replaces the link.

## Limits

- KaiPay's page works only in a browser on the same computer, so not from a diner's phone.
- Callbacks are matched by payment ID, which SettleTable learns only from a status read. If a diner pays and closes
  the tab, the result shows when somebody opens the meal again while KaiPay is reachable.
- "Paid" means a simulated authorization. It does not prove who pressed Pay.
- The limits are per server process and start again after a restart.
- The address is cleaned of `?reference=` also where the feature is off, because the page learns the setting only
  from a meal.
- Not run against a real KaiPay. The tests use a server that follows its documentation.
