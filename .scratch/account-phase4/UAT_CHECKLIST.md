# Phase 4 UAT checklist: accounts, My meals, devices and recovery

For the owner to run or approve (roadmap §12 Phase 4, "formal computer-use UAT"). Nothing here has been run against the live site. Spec: [SPEC.md](SPEC.md).

## Before you start

- [ ] Phase 4 is deployed (the owner decides when). Until then, every section can be rehearsed on a local copy in desktop Chrome or Edge. A second browser profile plays the "phone" (a real phone cannot reach `localhost`), so its device shows as, for example, "Chrome on Windows" rather than "Chrome on Android". From the repository folder:

  ```powershell
  $env:SETTLETABLE_ACCOUNTS_ENABLED = '1'; py -3.14 tools/run_demo.py --host localhost --port 8765 --db .local/uat.sqlite --mock-ocr --mock-notion
  ```

  Open exactly `http://localhost:8765`. The `--host localhost` matters: the server only accepts form posts from the address it was started on, so `127.0.0.1` in the browser would refuse every sign-up. Chrome and Edge accept the secure account cookie on `localhost`; some embedded preview browsers do not. Google sign-in is off in this setup. Never use port 8000 locally; that is production.
- [ ] A quiet database and photo backup exists from before the deploy.
- [ ] Two real devices: a desktop browser ("laptop") and the POCO F6 in Chrome ("phone"). A second person, or a private window, plays the other diner.
- [ ] Google sign-in is still in Testing, so every Google account used must be a listed test user.

Record for each step: pass or fail, device and browser, and a screenshot for any failure. Stop at the first failure that loses data or shows another person's information, and report it.

## A. Regression: guests are unaffected

1. [ ] Signed out, create a meal from the home page, invite a diner, and have the diner join as a guest (no account). Both can open the meal.
2. [ ] Scan or type a receipt, split items, finalize, record a payment and a peer transfer. Figures match what they were before accounts.
3. [ ] The guest diner never sees a sign-in prompt they must complete.

## B. Sign-in and My meals across devices

4. [ ] On the laptop, sign up with email and password (or sign in with Google). The header shows your name.
5. [ ] Create a meal while signed in. It appears in My meals as Organizer.
6. [ ] Join someone else's meal from an invite while signed in. It appears in My meals as "Diner as <name>".
7. [ ] Switch between the two meals from My meals at least four times. No "session required" screen appears.
8. [ ] On the phone, sign in to the same account. My meals shows the same meals, and the meal you organize opens with organizer controls (finalize, record payment).

## C. Signed-in devices (new)

9. [ ] On the laptop, open Account. "Signed-in devices" lists two entries: this laptop first, tagged "This device", and the phone (for example "Chrome on Android" on the POCO F6).
10. [ ] The list shows no codes, tokens or email addresses, only device names and times.
11. [ ] On the phone, open Account and tap "Sign out other devices". It reports "Signed out 1 other device." and only the phone remains.
12. [ ] On the laptop, nothing from the account is shown any more:
    - open My meals: you are sent to sign in, with "Your sign-in expired. Sign in again.";
    - reload a meal that was saved to the account: it shows "Session Required" with a "Sign in to open this meal" button.
13. [ ] On the phone, meals still open normally.
14. [ ] Sign back in on the laptop. All meals are back.
15. [ ] "Sign out everywhere" on Account still signs out every device, including the one you used.
16. [ ] At phone width the Account page has no sideways scrolling and every button is easy to tap.

## D. Organizer recovery on the host (new; needs host access)

Rehearse this on the local copy, with the commands below run from the repository folder in a second PowerShell window while the local server keeps running. On this laptop, the `docker compose exec …` commands in [docs/runbooks/account_admin.md](../../docs/runbooks/account_admin.md) act on **production**; use them only after the owner decides to, with a fresh backup first. Get the meal id from the meal's address (`#/meal/<meal id>`) and the account id (`acct_…`) from step 19.

17. [ ] Create a test meal while signed out (a guest organizer), then clear that browser's cookies so the organizer is locked out.
18. [ ] Sign up a fresh account for the "lost" organizer.
19. [ ] `py -3.14 -m settletable.admin find-account --db .local/uat.sqlite --email <that email>` prints exactly that account.
20. [ ] `py -3.14 -m settletable.admin link-organizer --db .local/uat.sqlite --meal <meal id> --account <acct_…>` (no `--confirm`) prints "would link (dry run; nothing changed)" with the right meal and organizer name.
21. [ ] The same command with `--confirm` added prints "linked". The account now sees the meal in My meals as Organizer and can finalize it.
22. [ ] Running `--confirm` again prints "already linked".
23. [ ] Pointing it at a meal whose organizer seat already belongs to a different account is refused and changes nothing.

## E. Audit log (new; needs host access)

24. [ ] `py -3.14 -m settletable.admin audit --db .local/uat.sqlite --limit 30` lists the events from sections B–D: account created, sign-ins, a failed sign-in (try one wrong password first), sign out of other devices, seats linked, and the admin link.
25. [ ] No line contains an email address, password, token or IP address.

## Sign-off

- [ ] All steps pass, or failures are listed with screenshots.
- Tester, date, devices and app version (`/static/app.js?v=` value from the page source): ____________________
