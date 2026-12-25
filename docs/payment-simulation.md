# Optional allocation authorization simulation

After finalization, an organizer can explicitly simulate authorization of one active
participant's accepted consumption amount. This is an authorization-only simulation:
no money moves and consumption, contributions, reimbursement and settlement remain
unchanged. A managed diner does not need a session to be an organizer's target.
An active diner can read only their own simulation. Only organizers can initiate, unless
["Pay with KaiPay"](#optional-pay-with-kaipay) is switched on: then a diner can start their own share.

The feature is disabled by default. To configure a supervised local demonstration,
set these server-process variables using private configuration outside source control:

| Variable | Meaning |
| --- | --- |
| `SETTLETABLE_KAIPAY_ENABLED` | `1` to enable; absent or `0` disables |
| `SETTLETABLE_KAIPAY_BASE_URL` | Fixed KaiPay origin, without path/query/user information |
| `SETTLETABLE_KAIPAY_CREDENTIAL` | Narrow integration bearer credential provisioned by the operator |
| `SETTLETABLE_KAIPAY_INTEGRATION_ID` | Stable UUID of the KaiPay integration binding |
| `SETTLETABLE_KAIPAY_NAMESPACE` | Stable installation UUID, retained with backups |

Enabled but missing or malformed configuration fails startup. Configuration is read
once at startup. It creates no account or credential. Retain the namespace, binding,
SQLite sidecar rows and corresponding KaiPay payment history together; never change
them to bypass a conflict or recreate a payment after lost history. Disable the
feature and investigate a restore inconsistency. Source publication does not enable
the feature, start a server or authorize public hosting.

HTTP is accepted only on loopback. Every off-host destination requires HTTPS with
normal certificate and hostname verification. DNS is resolved and pinned at client
startup; restart applies an operator destination change. Requests use direct sockets,
ignore proxy environment variables, do not follow redirects and do not forward
cookies, participant credentials, names, receipt content or Notion credentials.

## Where it is on the page

The simulation is a demo inside the card "Restaurant Payers & Bill Funding", in its own box "Demo: pay the
restaurant with KaiPay": below the real status and above the real payment forms. The box says that no money moves
and that the demo always uses the whole share. It has one row for each person whose simulation the reader may see:
a diner only their own, the organizer every active person with an amount. "Final Apportionment Summary" shows names
and shares only. Installations with the simulation switched on get this place without a setting; where it is off,
nothing about it is on the page.

| Restaurant bill | What the box shows |
| --- | --- |
| Something is still unpaid | Every row, with the buttons its state allows |
| Fully paid | Only rows with a result, a pending or uncertain request, or a failed status read. They keep "Refresh status" and have no button to pay, simulate or retry. Without such a row the box is gone |
| Open again, because a restaurant payment was reversed | As for unpaid |

The buttons are hidden on the page only; the server does not check whether the bill is paid. Somebody who is at
KaiPay when the bill gets paid can still press Pay there. That changes no money, and the result is shown.

Approved simulated payments have a line of their own, with a dashed border, under the real funding status. It stays
after the bill is paid and never counts as funding: the status, the progress bar, the balances and the settlement
don't use it.

- The organizer: "Simulated: RM 40.00 approved in KaiPay at the last check (2 of 3 people). Not real money, so it
  isn't counted here." The amount is the sum of the approved people's whole shares. The second number counts active
  people whose share is above zero. Somebody whose last status read failed doesn't count as approved.
- A diner: "Simulated: your RM 20.00 was approved in KaiPay. Not real money, so it isn't counted here."

## Local HTTP interface

`POST /api/meals/{meal}/participants/{participant}/payment-simulation` accepts an empty
body or `{}`. Existing session, action-header and same-origin checks apply. No caller
amount, merchant, customer, callback or reference is accepted. The corresponding GET
allows the current organizer or participant self and never creates an intent or
dispatches PUT. Missing local intent returns `exists: false` and `NOT_SENT` (or
`NO_PAYMENT_NEEDED` for zero consumption) without remote I/O.

Successful responses use `{"ok":true,"payment_simulation":{...}}` with a local
`state`, `exists`, opaque `clientReference`, immutable finalization `basis`, optional
`paymentId`, `paymentVersion`, `paymentStatus`, `paymentUpdatedAt`, local `observedAt`
and `retryAfter`. Pending or uncertain results may return 202; this does not establish
remote acceptance. Responses are not cached. The browser receives no machine secret.

The basis is the unique accepted Finalize actor/command and original committed result,
including its revision, financial revision, SHA-256 digest, exact participant ID and
accepted integer sen amount. A UUIDv5 reference derives from the installation namespace
and compact ASCII JSON array `["allocation-authorization-v1",mealId,finalizeActorId,
finalizeCommandId,participantId]`. Amount, current revision, credentials and retry count
never enter the reference. Missing, ambiguous, malformed or conflicting retained
basis fails closed. Accepted command/result bytes are preserved.

An additive `payment_simulations` SQLite table freezes the nonfinancial intent in a
short authorized transaction. The server releases the write lock before contacting
KaiPay and rechecks current access before dispatch and before returning the result.
Each action sends at most one request: PUT or GET to KaiPay's
`/v1/integrations/payments/{clientReference}`. A request contains only `amountCents`
and literal `MYR`. Zero consumption never creates a remote payment.

## Outcomes and recovery

`AUTHORIZED`, `DECLINED` and definitive `FAILED` are distinct terminal simulation
outcomes. `CREATED` and `PROCESSING` map to `PENDING`; an unresolved timeout can remain
pending indefinitely. A transport failure is `REQUEST_UNKNOWN` or `UNAVAILABLE`,
never definitive payment failure. A reference conflict is `CONFLICT`. Unsupported
remote states, including later capture/refund states, become `UNEXPECTED_STATUS` and
stop automatic actions. No capture, refund, journal or settlement request exists here.

The page shows these three results in a box with an icon and one sentence:

| Result | Who is looking | Sentence |
| --- | --- | --- |
| ✓ Simulated authorization approved | Anyone | Simulation only: no money moved and the bill is unchanged. |
| ✕ Simulated authorization declined | The diner, own share | This simulated payment was declined and can't be tried again, so ask the organizer how to settle your share. |
| | The organizer, someone else's share | … so agree with (name) on how to settle this share. |
| | The organizer, own share | … so settle your share as usual, without KaiPay. |
| | Anyone, when the person owes nothing | … but you don't owe anything on this bill. / … but (name) doesn't owe anything on this bill. |
| ! Simulated authorization failed | As for declined | This simulated payment failed and can't be tried again, … |

"Can't be tried again" holds for the organizer too. A share has one reference, KaiPay takes one payment for
it, and the page offers no new payment after a final result; "Refresh status" only reads. A finalized bill can't
be reopened, so it never gets a new reference. Whether someone owes something is the balance under "Peer
Settlements & Reimbursements" on the same page. All other states stay plain text.

There are no automatic PUT retries. Refresh status after uncertainty; an explicit
organizer retry preserves the same reference and amount. If no status check has
confirmed a missing reference, that retry first performs GET and returns. A later
explicit retry may repeat the identical PUT. GET 404 is never evidence of definitive
rejection. Retained payment identity and monotonically increasing versions prevent
stale responses from overwriting newer observations; equal-version conflicts fail
closed. Manual refresh can detect unsupported changes after a terminal observation.

The client permits four simultaneous requests, a two-second connect timeout, a
five-second whole-request deadline and an 8 KiB response limit. Truncated responses,
invalid types, mismatched identities/amounts, duplicate fields and invalid content
fail closed. HTTP 429 imposes a shared bounded Retry-After cooldown. HTTP 400/401/403
suspends further wire attempts until operator correction and process reload/restart.
These client admission controls are process-local and reset on restart.

Visible polling uses read-only GET at elapsed 2/5/10/30/60/90/120 seconds, then stops.
It pauses while the page is hidden. Manual refresh or revisiting can resume reads.
A page opened in a background tab reads nothing. When the tab is first shown, it reads the status of each person whose
status was never read; showing it again later adds no reads.
No background worker promises progress while users are absent. Before any real
deployment, rehearse stopped-writer backup/restore; old binaries tolerate the extra
table, which must not be destructively removed to reverse feature enablement.

## Optional signed callbacks

KaiPay can also send the result itself, so it is recorded when nobody has the page open. This is off
by default and needs the simulation above. Polling keeps working and stays the fallback.

| Variable | Meaning |
| --- | --- |
| `SETTLETABLE_KAIPAY_WEBHOOK_MERCHANT_ID` | UUID of the KaiPay merchant, in lowercase |
| `SETTLETABLE_KAIPAY_WEBHOOK_KEYS` | One or two `<key ID>:<secret>`, separated by a comma without spaces, as KaiPay shows them. Use two only while replacing a secret |

Set both or neither. Startup fails if one is missing or malformed, or if `SETTLETABLE_KAIPAY_ENABLED`
is not `1`. Keep the secrets outside source control and out of command arguments. The address to
enter in KaiPay is `http://127.0.0.1:<port>/api/integrations/kaipay/events`. KaiPay sends only to
that computer, so run SettleTable there as a plain process with `python -m settletable.wsgi`, its own
`SETTLETABLE_PORT` and `SETTLETABLE_DB_PATH`, `127.0.0.1:<port>` in `SETTLETABLE_ALLOWED_HOSTS` and
`SETTLETABLE_SERVER_ORIGIN=http://127.0.0.1:<port>`. Open the page at that same address. A container cannot be reached at that address.

The route follows KaiPay's [webhook contract](https://github.com/KAIYI7/KaiPay/blob/0ec28b9045a1ec29620bdda4268649a850189030/docs/webhooks.md).
The signature is its only credential; it ignores cookies, bearer credentials, the action header and
the origin.

| Answer | When |
| --- | --- |
| 200 | The event is stored, or was stored before. For KaiPay's test event: the signature is right, and the answer carries the proof |
| 400 | Signed, but malformed, for another merchant, or `Webhook-Id` differs from the body |
| 401 | Wrong or unclear signature, unknown key, or a time more than 300 seconds away |
| 404 | Not configured, or not a POST |
| 409 | Another event with this ID is already stored |
| 411, 413 | No `Content-Length`, or more than 4096 bytes |
| 5xx | It may not be stored. KaiPay sends it again |

Events are kept in `payment_simulation_events` and change nothing else: not the polled status and no
money on the bill. While the poll is pending, a stored result is shown as "confirmed by callback" and
the response has `"source":"callback"`; a polled result has `"source":"poll"`. A different result,
amount or currency gives `CONFLICT`. Captures and refunds are stored but not shown. Events for
payments unknown here are deleted once they are older than 30 days, when the next event is stored or
SettleTable starts (`tools/run_demo.py` does not do this at its start). To turn callbacks off, remove both variables and
restart. Reasons and limits: [specification](../.scratch/payment-callbacks/SPEC.md).

## Optional "Pay with KaiPay"

With the button "Pay with KaiPay (demo)" a diner opens KaiPay's own page for their share, presses Pay there and comes
back. It is the same simulated
authorization with the same reference: **no money moves and nothing on the bill changes.** It is off by
default and needs the simulation above. Callbacks are optional and work with it.

| Variable | Meaning |
| --- | --- |
| `SETTLETABLE_KAIPAY_CHECKOUT_ORIGIN` | Where KaiPay's page is: exactly `http://localhost:<port>`, the same value as KaiPay's `kaipay.checkout.page-origin`. Absent: off |

Startup fails for any other form, or if `SETTLETABLE_KAIPAY_ENABLED` is not `1`.

**Switching on: KaiPay first.**

1. Update KaiPay to `58d7f64` or later and switch on its
   [payer checkout](https://github.com/KAIYI7/KaiPay/blob/58d7f64e9af773b79182bee69d802250dda53931/docs/integration-api.md#payer-checkout).
   It works with a portal key, not with an operator binding. An older KaiPay answers this route with 403, and
   that stops **all** of SettleTable's KaiPay calls until SettleTable restarts.
2. In KaiPay, have `http://127.0.0.1:<port>/` of SettleTable approved as the return address. Without one,
   payers get no button back.
3. Run SettleTable as a plain process at that address, as described for the callbacks above, set the variable
   and restart. Open the page at `http://127.0.0.1:<port>`, not at `localhost`: the way back leads there, and
   the browser keeps the two apart.

**Switching off: remove this variable first** and restart, then switch off KaiPay's page.

`POST /api/meals/{meal}/participants/{participant}/payment-checkout` takes an empty body or `{}`, with the same
session, action-header and same-origin checks as the simulation. A diner may start their own share, an organizer
that of any active participant. SettleTable stores the same row as the simulation, asks KaiPay once with
`PUT /v1/integrations/checkouts/{clientReference}`, checks access again and only then answers.

| KaiPay | Stored | Answer |
| --- | --- | --- |
| A link | No payment data | 200 with `checkout_url` and `payment_simulation` |
| A payment exists | As a status read stores it | 200 or 202, `checkout_url` null |
| No answer, a malformed one, 429, 5xx, or no free slot | Nothing new | 503 `checkout_retry`, with `retry_after`: KaiPay's time if it named one, at least 15 seconds |
| 404, a link to another page, 400, 401, 403, or calls already stopped | Nothing new | 503 `checkout_unavailable` |
| 409 | `CONFLICT` | 200, `checkout_url` null |
| Not asked: the share is final or zero | Nothing new, except the row of a first request for a zero share | 200, `checkout_url` null |
| Not asked: own limit reached | Nothing new | 429 `rate_limit_exceeded`, with `retry_after` |
| Not asked: the variable is absent | Nothing | 503 `checkout_disabled`, after authentication |

If KaiPay sends a link although a payment ID is already stored here, for example after its database was
restored, the link is not passed on and the stored state is shown.

- Own limit: one start per share every 15 seconds and 20 a minute in total, per server process.
- The link is a secret for 30 minutes: whoever has it can press Pay. It is checked against the variable, given
  to the caller once, and never stored or logged. If it leads to another page, one warning without the link
  names the variable to check.
- A share without a payment goes back to `NOT_SENT`, shown as "No payment has arrived yet", as soon as KaiPay
  says that it has none. Without the variable, one failed read leaves it `UNAVAILABLE`, as before.
- KaiPay opens `/?reference=<clientReference>` on the way back. The page removes that query and reopens the meal
  only if the same tab started this payment. **The return proves nothing**: the result comes from KaiPay's
  answer to a status read, and access still needs the session.

Limits:

- KaiPay's page works only in a browser on the same computer, so not from a diner's phone.
- Callbacks are matched by payment ID, which SettleTable learns only from a status read. If a diner pays and
  closes the tab, the result shows when somebody opens the meal again while KaiPay is reachable.
- "Paid" means a simulated authorization. It does not prove who pressed Pay.
- Not run against a real KaiPay yet.

Reasons: [specification](../.scratch/payment-checkout/SPEC.md).

Run focused synthetic tests with `python -m unittest discover -s tests -p
test_payment_simulation.py -v` (callbacks: `-p test_payment_events.py`,
Pay with KaiPay: `-p test_payment_checkout.py`), `node tools/test_kaipay_demo_placement.mjs` for the place on the
page and what each state offers, the full suite with `python -m unittest discover -s
tests -v`, and browser regressions with `node tools/e2e_browser_test.mjs`,
`node tools/verify_payment_callback_flow.mjs` and `node tools/verify_payment_checkout_flow.mjs`.
