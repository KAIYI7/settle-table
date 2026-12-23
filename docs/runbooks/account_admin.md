# Account administration on the host

The `settletable.admin` command recovers a meal's organizer seat for a signed-in account and shows account security events. It reads the SQLite database file directly. It has no web route, so only someone with access to the host and the data volume can use it. To delete an account, a meal or a person's name, follow [data_deletion.md](data_deletion.md). Spec: [`.scratch/account-phase4/SPEC.md`](../../.scratch/account-phase4/SPEC.md) §3–§4.

## When to use it

An organizer created a meal before accounts existed (or as a guest), then lost their browser session, so the meal is not in their My meals and nobody can run it. Once they have an account, you can attach the meal's organizer seat to that account.

## Before you start

- Take a backup of the database first, as for any production change.
- In Docker, run every command inside the app container. The database is `/data/settletable.sqlite`:

  ```powershell
  docker compose exec settletable python -m settletable.admin --help
  ```

- The server can keep running. SQLite serializes the single write; if the database is busy, the command says so and you can run it again.

## 1. Find the account

Ask the organizer which email they sign in with:

```powershell
docker compose exec settletable python -m settletable.admin find-account --db /data/settletable.sqlite --email organizer@example.com
```

This prints each matching account id (`acct_…`), name, status and sign-in methods. It changes nothing.

The read-only commands (`find-account`, `audit` and the dry run) open the file in SQLite read-only mode. SQLite may still create empty `settletable.sqlite-wal` and `-shm` files next to it if they are missing; that is normal and is not a write to the database.

## 2. Dry run

```powershell
docker compose exec settletable python -m settletable.admin link-organizer --db /data/settletable.sqlite --meal <meal-id> --account <acct-id>
```

Without `--confirm` nothing changes. Check the printed meal, organizer name and account name.

## 3. Apply

Run the same command again with `--confirm` added. The account can then open the meal from My meals with full organizer controls. The command records an `admin_linked_organizer` audit event. It also deletes any transfer screenshots on the organizer's waiting payments, because someone new can now open that seat. The person who sent each one can add it again.

The command always plans read-only first, so it refuses, and changes nothing, when:
- the meal or account does not exist, or the account is suspended;
- the organizer seat is already linked to a different live account. The app has no way to remove an organizer seat from an account; the seat changes hands only when the current organizer issues a new organizer link and someone redeems it. Deciding between two accounts is left to a person;
- the account already holds a different seat in the same meal.

Running it twice is safe: the second run reports `already linked`.

## Reading the audit log

```powershell
docker compose exec settletable python -m settletable.admin audit --db /data/settletable.sqlite --limit 50
```

Add `--account <acct-id>` for one account. Events: sign-up, sign-in success and failure, password change, password reset link requested, password reset, sign-out, sign-out everywhere, sign-out of other devices, seats linked to or unlinked from accounts, and admin links. Rows hold no passwords, tokens, emails or IP addresses. The log keeps the newest 200 events and 50 failed sign-ins per account, 1,000 events with no account, and 200,000 events in total.
