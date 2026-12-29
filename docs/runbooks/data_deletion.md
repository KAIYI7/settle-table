# Handling a deletion request

The privacy policy at `/privacy` tells people to email `privacy@kybuilds.com` to have their data deleted. This runbook covers what to do with that email. Spec: [`.scratch/data-deletion/SPEC.md`](../../.scratch/data-deletion/SPEC.md).

**These commands cannot be undone.** Each one first shows what it would delete and changes nothing. It deletes only when you repeat it with the code that the dry run printed.

## 1. Check who is asking

Never ask for a password, an invite link or a recovery link.

- **For an account:** the request must come from the email address on the account. Anyone can fake a sender address, so reply to that address and wait for a confirmation before deleting anything. If `find-account` (section 4) shows `email_verified=no`, the app never checked that address, so also ask for the display name on the account and one meal in it.
- **For a whole meal or its photo:** only the organizer may ask. Knowing the meal ID and a name proves nothing, because everyone in the meal knows both. Accept one of these:
  - The request comes from the email address of the account that holds the organizer seat. Section 4 shows the seat marked `(organizer)`. If it also says `(seat no longer linked)`, someone else may have taken over the meal, so this does not count: use the next check.
  - They prove that they control the meal. Do the dry run in section 5 and note the `organizer_claims` number. Ask them to open the meal and press **Create Recovery Link**, without sending you the link. If the button says **Copy Recovery Link**, they must reload the page first. Do the dry run again: the number must have gone up by one. Their older recovery links stop working, so tell them to save the new one if the meal is staying.
- **For one person's name in a meal:** if they have no account, ask the meal's organizer to confirm, once the organizer has passed the check above.
- If you can't confirm who is asking, don't delete anything. Say what is missing.

## 2. Choose what to delete

| They want | Do this |
| --- | --- |
| Their account gone | Handle each of their meals first, as below. Then `delete-account` |
| A meal they organized gone | `delete-meal`. It disappears for everyone in it, so tell the organizer to warn the group first |
| Only the receipt photo gone | `delete-photo`. Before the meal is finalized, the organizer can also do this in the app |
| Their name out of someone else's meal | `remove-diner`. The bill stays correct for the others |
| Only their payment details or QR code gone | They can press **Remove** under **How people pay you** in the meal. If they cannot open the meal any more, use `remove-diner`, which also removes their name |
| Only a transfer screenshot gone | The person who added it can press **Remove** under the waiting payment. Answering the payment (confirm, not received or cancel) also deletes it. Otherwise use `remove-diner`, which also removes their name |

## 3. Before you start

- Check that last night's backup worked:

  ```powershell
  py -3.14 tools\offsite_backup.py status
  ```

  The backup is for disasters. It is not an undo button: restoring it also loses everything anyone has done since it was taken. So check the names in each dry run carefully.

- The app can stay on. Run the commands inside its container, from `C:\LKY_Project\TabWise`.

## 4. Find the account

```powershell
docker compose exec settletable python -m settletable.admin find-account --db /data/settletable.sqlite --email person@example.com
```

It can list more than one account for the same email. Handle each one.

Then list what belongs to the account, including its meals. This is a dry run and changes nothing:

```powershell
docker compose exec settletable python -m settletable.admin delete-account --db /data/settletable.sqlite --account ACCOUNT_ID
```

A meal marked `(seat no longer linked)` was once theirs. Someone else may hold that seat now, so check the name in the meal before you remove anything.

## 5. Deal with each meal

To delete a meal, do the dry run first. It lists the people in the meal with their IDs (`O`, `D1`, `D2`), the photo, and any Notion copy:

```powershell
docker compose exec settletable python -m settletable.admin delete-meal --db /data/settletable.sqlite --meal MEAL_ID
```

Check the names, then repeat it with the code it printed:

```powershell
docker compose exec settletable python -m settletable.admin delete-meal --db /data/settletable.sqlite --meal MEAL_ID --confirm CODE
```

If the meal used the payment simulation, this also deletes the payment callbacks stored for it. A callback that arrives later, or whose payment was never matched to the meal, holds no name. It is deleted once it is older than 30 days, when the app next starts or stores another callback.

To delete only the receipt photo, do the same with `delete-photo`:

```powershell
docker compose exec settletable python -m settletable.admin delete-photo --db /data/settletable.sqlite --meal MEAL_ID
```

To remove one person instead, use their ID from the `delete-meal` list. Do the dry run, then repeat it with `--confirm CODE`:

```powershell
docker compose exec settletable python -m settletable.admin remove-diner --db /data/settletable.sqlite --meal MEAL_ID --diner D1
```

This clears their name and the notes and reasons they typed, and deletes the payment details and QR code they added to that meal. It also deletes the transfer screenshots on payments still waiting for an answer that they sent or were to receive, because a picture sent to them can show their name and account number. Screenshots on answered payments were already deleted. If someone in the meal had hidden this name from their suggestions, that record goes too, unless another of their meals still has the name. Their name can survive in other places, so look for it in the meal ID (it is made from the meal's title), the receipt photo, item and charge names, and notes typed by other people. If it is in the meal ID, only `delete-meal` removes it.

If the meal was exported to Notion, exporting it again does not replace the old page. Ask the organizer to edit or delete that page.

## 6. Delete the account

Run the dry run in section 4 again for a fresh code, then:

```powershell
docker compose exec settletable python -m settletable.admin delete-account --db /data/settletable.sqlite --account ACCOUNT_ID --confirm CODE
```

If the person is still in any of the listed meals, the command refuses. After `remove-diner` the meal stays listed, which is expected. Add `--keep-meals` once every meal in the list has been handled, or the person agreed to leave it as it is.

Signing in with Google again later creates a new, empty account. They can remove SettleTable's access at <https://myaccount.google.com/connections>.

## 7. Copies outside the database

- **Nightly backups** in Google Drive are encrypted and expire by themselves, the last after about 8 weeks, as long as the nightly backup keeps running. Google Drive may then keep a deleted file in its bin for a while.
- **Backups made by hand or before a deploy** never expire. Delete the old ones yourself, and keep the newest good one until the next nightly backup has run:
  - the folders in `C:\Users\user\SettleTableBackups` whose names start with `pre-`. **Never delete `offsite-automation` there:** the nightly backup runs from it;
  - `.local\backups` in the project folder;
  - manual archives in Google Drive;
  - any other computer that used to run the site: its Docker volume and its backups;
  - if you ever restored a backup, the old copies it left next to the database, named `.pre_restore_archive_…` or `….pre_restore_….bak`.
- **Notion:** if the dry run showed an export, ask the organizer to delete that page. You can't do it for them.
- **Their own browser** may still list the meal under recent meals. The link no longer opens. A browser that opened the meal may also hold a summary of that person's own part for offline use. It goes when they next open the meal online, or the first time they open the app more than 24 hours after last seeing the bill.

## 8. Keep a record and reply

Write down the date, the command and the IDs you used (account, meal and, for `remove-diner`, the diner) in a private note outside the database. Do not write down the name or email.

You need this if you ever restore a backup taken before the deletion, because the restore brings the data back. After any restore, repeat every deletion made since that backup.

Then tell the person what was deleted, and that encrypted backup copies expire within about 8 weeks. Only say that once you have dealt with the copies in section 7.

## If something goes wrong

A deletion is finished only when it prints `Done.` If it stopped in any other way after you gave the code, do the dry run again. The deletion went through, and you only need to run `compact` (below) to finish it, if the dry run now says:

- after `delete-meal` or `delete-account`: the meal or account is not found;
- after `delete-photo`: `no_photo`;
- after `remove-diner`: the diner is already called `Removed diner (…)`.

| Message | What it means |
| --- | --- |
| `plan_changed` | Something changed since the dry run, or the code is wrong. Nothing was deleted. Do the dry run again |
| `busy` | The app was writing. Nothing was deleted. Try again |
| `photo_delete_failed` | The photo file could not be deleted, so the meal was kept. Do the dry run again |
| `photo_gone_meal_kept` | The photo was deleted but the rest was not. Nightly backups fail until you finish. Do the dry run again with `--photo-missing-ok` |
| `storage_error` | The database refused the change. Nothing was deleted. Try once more, then stop and ask for help |
| `erase_uncertain` | It is not known whether the deletion went through. Do the dry run again, as described above |
| `the database names a receipt photo that is not in that folder` | The command is looking in the wrong folder, or an earlier attempt was cut off after it deleted the photo. If the file is really gone, add `--photo-missing-ok` |
| `Run the compact command to finish` | The data is deleted, but old bytes may remain in the file. Run the command below. If it keeps saying busy, run it again after restarting the app |

```powershell
docker compose exec settletable python -m settletable.admin compact --db /data/settletable.sqlite
```

## Rehearsing

Practise on a copy, never on `/data`. Unpack a backup into a new, empty folder. Rename the database to `settletable.sqlite` and the photo folder to `receipt_photos`. The commands use the `receipt_photos` folder next to the database you name, so never put a copy of the database next to the original.

```powershell
py -3.14 -m settletable.admin delete-meal --db C:\path\to\copy\settletable.sqlite --meal MEAL_ID
```

Codes from a copy do not work on the real database. Delete the copy when you are done, because it holds real data.
