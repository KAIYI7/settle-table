# KaiPay's simulated-payment callbacks

**Status**: Implemented, off by default
**Risk class**: HIGH (a route that authenticates by signature, and new stored data)
**Schema change**: one new table, `payment_simulation_events`

Usage and configuration: [docs/payment-simulation.md](../../docs/payment-simulation.md#optional-signed-callbacks).
Wire contract: [KaiPay's docs/webhooks.md](https://github.com/KAIYI7/KaiPay/blob/0ec28b9045a1ec29620bdda4268649a850189030/docs/webhooks.md).

## Problem

SettleTable learns the result of a simulated authorization only while someone has the page open. If they
close it, or KaiPay stops, the result is not recorded.

## Rules

1. **Evidence only.** A callback is stored in its own table and nowhere else. It never changes the bill, a
   contribution, a transfer, a receipt, or the polled status in `payment_simulations`.
2. **Off by default.** Without configuration the route is 404 and polling answers exactly as before, without the
   `source` field. Incomplete or malformed configuration fails startup.
3. **The signature is the only credential.** The route is handled after the Host check and before cookies,
   `Authorization`, the action header and the origin check, and never reads them. Nothing is parsed and the
   database is not opened before the signature and time are checked.
4. **200 means stored.** The answer follows the commit. Failures of our own are 5xx, which KaiPay retries.
   Refusals are 4xx, which are final.
5. **Order does not matter.** The shown state comes from the set of stored events and the polled status.

## Shown state

| Polled | Matching result events | Shown | `source` |
| --- | --- | --- | --- |
| Pending | one result | that result | `callback` |
| Approved, declined or failed | none, or the same result | the polled result | `poll` |
| Any known payment | another result, amount or currency, or two different results | `CONFLICT` | none |
| Anything else | | as without callbacks | none |

- Only `payment.authorized`, `payment.declined` and `payment.failed` count. Captures, refunds and unknown types
  are stored and never shown.
- An unsupported polled status (`UNEXPECTED_STATUS`) already asks for an operator's review, so an agreeing event
  does not hide it.
- Until a poll has found the payment ID, an event cannot be matched. The existing "refresh first" step finds it.

## Why this way

- **Not written into the polled row.** Events carry no payment version. Writing them there would make a slower,
  honest poll look like a conflict.
- **`payment_simulation.py` is unchanged.** Tests pin its bytes. The shown state is worked out in
  `payment_events.py` after the existing permission checks have allowed the read.
- **The key is `(merchant_id, event_id)`,** as the contract says, not the event ID alone.
- **Unknown types get 200.** They are correctly signed, and a refusal would be final.
- **Extra fields are ignored,** so KaiPay can add one without breaking this receiver. Decimal numbers and deep
  nesting are still refused anywhere in the body, as for every request here.

## Deleting

- Events that match no simulation here are deleted once they are older than 30 days, when another event is
  stored and at startup. KaiPay retries for 24 hours, so duplicates are still recognized.
- `delete-meal` deletes the events of the meal's payments and lists them in its dry run. An event whose payment ID
  was never learned, or that arrives after the deletion, cannot be linked to the meal and goes by the 30-day rule above.
  It holds a random payment ID, an amount, a status and times, and no name.

## Limits

- KaiPay sends only to `http://127.0.0.1:<port>`, so this works for two programs on one computer. The hosted site
  is not part of it, and the container cannot be reached at that address.
- Removing the configuration hides stored results again; the table stays.
- Not run against a real KaiPay yet. The tests use its published example.
