# Offline support

Roadmap item 4.2. Risk class: HIGH (new storage of personal data on the device; a service worker
sits between every visitor and the site).

## Problem

Restaurants often have poor signal. Reloading without signal shows the browser's error page, and
the person can no longer see what they owe. The same happens while the host restarts.

## Rules

- **F1 Opens without signal.** After one visit, the app's own screens open offline. The service
  worker stores only public files: the page shell, `app.js`, `style.css` and the logo. It never
  handles `/api/`, `/privacy`, `/terms`, other sites or anything but GET, and never stores an
  address, so invite and recovery tokens stay out of its cache.
- **F2 The network wins.** Pages come from the network whenever it answers within 4 seconds. The
  stored shell is used only when it does not, or when the host is down (a 5xx answer). A deploy
  therefore still reaches people on their next load, and an older server still works after a rollback.
- **F3 One saved bill.** The browser keeps a short summary of the last bill opened: meal name, the
  person's own name, their items and portions, their share, and whom they pay or are paid by. One
  bill only, read-only, with the time it was saved.
- **F4 Not kept.** Payment numbers, bank labels, QR codes, receipt photos, transfer screenshots (or
  that there is one), invitations, recovery links, credentials, other people's items and other people's balances.
- **F5 Goes away.** The saved bill is deleted when the person leaves the room, signs out, is told
  their session for that meal has ended, or has to choose between two seats; when their account
  turns out to be signed out; and 24 hours after it was last refreshed (on the next time the app
  opens). It is shown only on the "Can't reach SettleTable" screen.
- **F6 Recovers by itself.** That screen retries about every 5 seconds while visible, when the
  browser reports a connection, and on "Try again". Each try waits longer, up to 20 seconds, so a
  slow connection gets through as well. It then opens the page originally asked for.
- **F7 Not a failure of something else.** An answer from the app, such as "session ended" or "busy",
  is shown as before and never as being offline.
- **F8 Can be installed.** A web app manifest and a 512 pixel icon.

## Limits

- The first visit needs a connection. Nothing can be changed offline.
- On iPhone an installed app does not share Safari's cookies, so a guest seat opened in Safari is
  not there. Signing in to an account works. The app does not prompt people to install it.
- After a connection that hangs, the stored files can stay one version behind until the phone drops
  that connection. Pages still come from the network, so this matters only offline.
- A phone that stays offline keeps the saved bill past 24 hours but does not show it.
- With the meal open in two tabs, an answer that arrives just after leaving in the other tab can save
  a guest's bill again. The tab's next check deletes it, or it goes after 24 hours.
- After a rollback to a build without offline support, nothing deletes a bill that was already saved.
  Roll back to a build that still removes `settletable_saved_bill`, or say so to the people affected.
- Deleting a meal on the server cannot reach a phone. The copy there goes as in F5.
