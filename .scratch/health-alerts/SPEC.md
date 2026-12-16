# Alerts when the site is down or a backup fails

Roadmap items 3.1 and 3.2. Risk class: MEDIUM (operations; no change to the app or its data).

## Problem

Production runs on one laptop. Nothing tells the owner when the site goes offline or the nightly
backup fails. The 13 December 2026 backup failed and was only found by looking.

## Rules

- **A1 Checked from outside.** A scheduled GitHub Actions workflow does the checking, so a laptop
  that is off, asleep or offline is still noticed. No new account or paid service: the repository is
  public, so its Actions minutes are free.
- **A2 Site.** `GET https://settle.kybuilds.com/healthz` must return 200 with `"ok": true`. Four
  tries over 90 seconds, so a normal deploy (about 10 seconds) is not reported.
- **A3 Backup.** `offsite_backup.py run` reports `ok` or `failed` and the time, as the repository
  variable `SETTLETABLE_BACKUP_REPORT`, using the owner's existing `gh` sign-in. The workflow
  alerts on `failed`, on no report for 36 hours, and on a value it cannot read. Reporting is off
  until `report_repo` is set, and a failed report never fails a backup.
- **A4 One alert per problem.** A problem opens one GitHub issue assigned to the owner, and GitHub
  emails them. While it is open nothing more is sent. On recovery the issue gets a comment and is
  closed. Only issues opened by the workflow's own bot are read or closed.
- **A5 Cannot tell is its own alert.** If Cloudflare challenges, blocks or rate-limits the checker on
  the last try, one "cannot be checked" issue opens and the outage issue is left as it is. If GitHub
  itself refuses to open or close an issue, the run fails.
- **A6 Public.** Issues, variables used in runs and logs of this repository are public. They say
  only that the site or backup has a problem, and when. Error text, paths, meal counts and archive
  names stay in `backup.log` on the laptop.

## Limits

- GitHub starts scheduled runs late when busy, sometimes by more than 30 minutes, and may skip some.
- GitHub turns off schedules in a public repository after 60 days without activity. Do not count on
  being told.
- A site that keeps going up and down sends one alert each time it goes down.
- The workflow names this repository and skips every run if the repository is renamed.
- Nothing alerts if reporting was never set up correctly, so setup ends with checking the variable.
- Only `/healthz` is checked. A fault that leaves it working is not noticed.
