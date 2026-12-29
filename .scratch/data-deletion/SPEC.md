# Deletion requests: offline erasure commands and runbook

Status: **Accepted by the orchestrator, 2026-12-12.** Risk class **HIGH**: irreversible deletion of shared financial records and personal data, with the append-only triggers lifted inside one transaction.
Why: the [privacy policy](../../settletable/static/privacy.html) promises deletion on request, and the app has no way to do it. Builds on the host CLI in the [Phase 4 spec](../account-phase4/SPEC.md) §4.

## 1. Commands

All are host-only (`python -m settletable.admin`), never HTTP. The four deletion commands are a dry run by default.

| Command | Effect |
| --- | --- |
| `delete-account --account ID [--keep-meals]` | Deletes the account, its sign-in identities, password hash, sessions, meal links, sign-in throttle and audit events. Meal records stay. |
| `delete-meal --meal ID [--photo-missing-ok]` | Deletes every row that belongs to the meal, and its receipt photo files. |
| `delete-photo --meal ID [--photo-missing-ok]` | Deletes only the receipt photo. The app refuses this after finalization, but the privacy policy offers it by email. |
| `remove-diner --meal ID --diner ID` | Replaces one person's name with `Removed diner (ID)` and clears the notes and reasons that person typed. Like `delete-meal`, it also drops hidden-name records that match nobody any more (`.scratch/recent-diners/SPEC.md` H3). Amounts and shares stay, because the bill is shared. |
| `compact` | Rewrites the database file and empties the write-ahead log, so deleted content does not linger in free pages. The other four run this themselves. |

## 2. Invariants

- **E1 Dry run first.** Without `--confirm CODE` nothing changes. The dry run opens the file read-only and prints CODE, a digest of the plan, the database path and the photo folder, so a code from a rehearsal copy does not work on the original. The plan is recomputed inside the write transaction; a different plan is refused as `plan_changed`.
- **E2 All or nothing.** Database changes are one `BEGIN IMMEDIATE` transaction with foreign keys enforced. Any failure rolls back.
- **E3 Ledger protection stays.** The append-only triggers are dropped and recreated from their stored SQL inside that same transaction, and the trigger set must be identical before commit. Other connections never see them missing.
- **E4 Complete by construction.** Tables are found by their `meal_id` or `account_id` column, so a table added later is covered. Audit rows about a deleted meal keep the event but lose the meal id, which is made from the meal's title.
- **E5 Photo before commit.** Photo files are deleted after all database checks pass and before commit. The start-up sweep ignores files of unknown meals, so a file left after commit would stay for ever. If the process dies in between, the meal is still there and the command can be repeated with `--photo-missing-ok`. Until then backups fail, because the recorded photo is missing; the command says so when it can.
- **E6 Right folder.** The photo folder is `receipt_photos` next to the database unless `--photos` is given. The environment is not read, so a rehearsal in its own folder cannot reach the live photos. A database copy placed next to the original shares its photo folder; the runbook forbids that. A recorded photo that is missing from the folder is refused.
- **E7 No surprise about meals.** `delete-account` refuses to apply while the person is in any meal the account was linked to, including seats that were unlinked later, unless `--keep-meals` is given. The dry run lists them.
- **E8 Finalization stays valid.** `remove-diner` rewrites a stored command only if it carries a note or reason typed by that person, and recomputes its digest. Finalize commands never carry one.
- **E9 Accountable.** Each command appends one audit event with no account id. `delete-meal` and `delete-account` record no id at all.
- **E10 No secrets or typed text in output.** Output shows ids, names, counts, photo filenames and Notion links, never tokens, hashes or note text.

## 3. Out of scope

Backups and Notion pages (the runbook covers both), self-service deletion in the app, and other places a removed diner's name can survive: the meal ID, the receipt photo, item and charge names, and notes typed by other people. `remove-diner` names these and warns when the person's device can still open the meal.

## 4. Review record

The first independent review (head `7fffe5b`) failed the change on four points: the runbook could lead the operator to delete the backup automation folder, its identity check let any diner pose as the organizer, unlinked seats were hidden by `delete-account`, and the policy's photo promise had no command. All four were fixed, with the confirm code bound to its paths and tests added for the surviving mutations.
