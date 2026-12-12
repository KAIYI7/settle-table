# Handling a deletion request

The privacy policy at `/privacy` tells people to email `privacy@kybuilds.com` to have their data deleted. This runbook covers what to do with that email. Spec: [`.scratch/data-deletion/SPEC.md`](../../.scratch/data-deletion/SPEC.md).

**These commands cannot be undone.** Each one first shows what it would delete and changes nothing. It deletes only when you repeat it with the code that the dry run printed.

## 1. Check who is asking

- **They have an account:** the request must come from the email address on the account. Anyone can fake a sender address, so reply to that address and wait for a confirmation before deleting anything.
- **They joined without an account:** ask for the meal's ID and the name they used. They cannot prove who they are, so ask the meal's organizer to confirm if you don't know the person yourself.
- Never ask for a password, an invite link or a recovery link.

## 2. Choose what to delete

| They want | Do this |
| --- | --- |
| Their account gone | Handle each of their meals first, as below. Then `delete-account` |
| A meal they organized gone | `delete-meal`. It disappears for everyone in it, so tell the organizer to warn the group first |
| Their name out of someone else's meal | `remove-diner`. The bill stays correct for the others |
| Only the receipt photo gone, after the meal was finalized | There is no command for this yet. Offer to delete the whole meal |

## 3. Before you start

- Check that last night's backup worked, in case you delete the wrong thing:

  ```powershell
  py -3.14 tools\offsite_backup.py status
  ```

- The app can stay on. Run the commands inside its container, from `C:\LKY_Project\TabWise`.

## 4. Find the account

```powershell
docker compose exec settletable python -m settletable.admin find-account --db /data/settletable.sqlite --email person@example.com
```

Then list what belongs to the account, including its meals. This is a dry run and changes nothing:

```powershell
docker compose exec settletable python -m settletable.admin delete-account --db /data/settletable.sqlite --account ACCOUNT_ID
```

## 5. Deal with each meal

To delete a meal, do the dry run first. It lists the people in the meal with their IDs (`O`, `D1`, `D2`), the photo, and any Notion copy:

```powershell
docker compose exec settletable python -m settletable.admin delete-meal --db /data/settletable.sqlite --meal MEAL_ID
```

Check the names, then repeat it with the code it printed:

```powershell
docker compose exec settletable python -m settletable.admin delete-meal --db /data/settletable.sqlite --meal MEAL_ID --confirm CODE
```

To remove one person instead, use their ID from that list. Do the dry run, then repeat it with `--confirm CODE`:

```powershell
docker compose exec settletable python -m settletable.admin remove-diner --db /data/settletable.sqlite --meal MEAL_ID --diner D1
```

This clears their name and the notes and reasons they typed. It cannot find their name inside a note typed by someone else or in an item name, so look for those in the app.

## 6. Delete the account

Run the dry run in section 4 again for a fresh code, then:

```powershell
docker compose exec settletable python -m settletable.admin delete-account --db /data/settletable.sqlite --account ACCOUNT_ID --confirm CODE
```

If meals are still linked, the command refuses. Add `--keep-meals` only if the person agreed to leave them as they are.

Signing in with Google again later creates a new, empty account. They can remove SettleTable's access at <https://myaccount.google.com/connections>.

## 7. Copies outside the database

- **Nightly backups** in Google Drive are encrypted and expire by themselves, the last after about 8 weeks.
- **Backups made by hand or before a deploy** never expire. Delete the old ones yourself: `C:\Users\user\SettleTableBackups`, `.local\backups` in the project folder, and any manual archive in Google Drive. Keep the newest good one until the next nightly backup has run.
- **Notion:** if the dry run showed a link, ask the organizer to delete that page. You can't do it for them.
- **Their own browser** may still list the meal under recent meals. The link no longer opens.

## 8. Keep a record and reply

Write down the date, the command and the account or meal ID in a private note outside the database. Do not write down the name or email.

You need this if you ever restore a backup taken before the deletion, because the restore brings the data back. After any restore, repeat every deletion made since that backup.

Then tell the person what was deleted, and that encrypted backup copies expire within about 8 weeks. Only say that once you have dealt with the copies in section 7.

## If something goes wrong

| Message | What it means |
| --- | --- |
| `plan_changed` | Something changed since the dry run, or the code is wrong. Nothing was deleted. Do the dry run again |
| `busy` | The app was writing. Nothing was deleted. Try again |
| `photo_delete_failed` | The photo file could not be deleted, so the meal was kept. Do the dry run again |
| `the database names a receipt photo that is not in that folder` | The command is looking in the wrong folder, or an earlier attempt was cut off after it deleted the photo. If the file is really gone, add `--photo-missing-ok` |
| `Run the compact command to finish` | The data is deleted, but old bytes may remain in the file. Run the command below. If it keeps saying busy, run it again after restarting the app |

```powershell
docker compose exec settletable python -m settletable.admin compact --db /data/settletable.sqlite
```

## Rehearsing

Practise on a copy, never on `/data`. The commands use the `receipt_photos` folder next to the database file you name, so copy both into one folder:

```powershell
py -3.14 -m settletable.admin delete-meal --db C:\path\to\copy\settletable.sqlite --meal MEAL_ID
```
