"""Offline host-level account administration (.scratch/account-phase4/SPEC.md §4).

Run on the host against the database file, never over HTTP:

    python -m settletable.admin find-account   --db PATH --email EMAIL
    python -m settletable.admin link-organizer --db PATH --meal MEAL_ID --account ACCOUNT_ID [--confirm]
    python -m settletable.admin audit          --db PATH [--account ACCOUNT_ID] [--limit N]

Deletion requests (.scratch/data-deletion/SPEC.md, docs/runbooks/data_deletion.md):

    python -m settletable.admin delete-account --db PATH --account ACCOUNT_ID [--keep-meals] [--confirm CODE]
    python -m settletable.admin delete-meal    --db PATH --meal MEAL_ID [--confirm CODE]
    python -m settletable.admin delete-photo   --db PATH --meal MEAL_ID [--confirm CODE]
    python -m settletable.admin remove-diner   --db PATH --meal MEAL_ID --diner DINER_ID [--confirm CODE]
    python -m settletable.admin compact        --db PATH

``link-organizer`` is a read-only dry run unless ``--confirm`` is given. So are the
deletion commands, whose ``--confirm`` needs the code the dry run printed. Nothing here
prints tokens, verifiers or password hashes. The web application never imports
this module.
"""
import argparse
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import sys
import tempfile

from . import erasure
from .authority import Authority, AuthorityError, plan_organizer_link

AUDIT_DEFAULT_LIMIT = 50
AUDIT_MAX_LIMIT = 1000
INCOMPLETE = 3  # exit status: deleted, but the database file still needs compacting

_REFUSALS = {
    'accounts_not_initialized': 'this database has no account tables (accounts were never enabled on it)',
    'meal_not_found': 'no meal with that id',
    'no_active_organizer': 'the meal does not have exactly one active organizer',
    'account_not_found': 'no account with that id',
    'account_inactive': 'the account is not active',
    'seat_held_by_other_account': 'the organizer seat is already linked to a different account. The app '
                                  'cannot remove an organizer seat from an account; it changes hands only '
                                  'when someone redeems a new organizer link for this meal',
    'account_holds_other_seat': 'the account already holds a different seat in this meal',
    'invalid_input': 'the meal id or account id is not well formed',
    'busy': 'the database is busy; try again in a moment',
    'commit_uncertain': 'the outcome is unknown; run the dry run again to see whether the link was applied',
    'storage_error': 'the database could not be updated',
    'diner_not_found': 'no diner with that id in this meal; the delete-meal dry run lists them',
    'plan_changed': 'the code does not match what would be deleted now. Nothing was deleted. Run the dry run '
                    'again, check it and use the new code',
    'photo_delete_failed': 'a receipt photo file could not be deleted, so the meal was kept. Fix the file '
                           'problem and start again from the dry run',
    'photo_gone_meal_kept': 'the receipt photo file was deleted, but the database change failed. Backups will fail '
                            'until you finish: start again from the dry run and add --photo-missing-ok',
    'no_photo': 'this meal has no receipt photo. If you were deleting it, that went through: run the compact '
                'command to finish',
    'erase_uncertain': 'the outcome is unknown. Run the dry run again. If it finds nothing, the deletion was '
                       'applied: run the compact command to finish',
}


class AdminError(Exception):
    pass


def _existing_db(path):
    db = Path(path)
    if not db.is_file():
        raise AdminError(f'database file not found: {db}')
    return db


def _read_only(db):
    """A connection that cannot write, so read commands and dry runs change nothing."""
    connection = sqlite3.connect(f'{db.resolve().as_uri()}?mode=ro', uri=True, timeout=1.0,
                                 isolation_level=None)
    connection.execute('PRAGMA query_only=ON')
    return connection


def _when(timestamp):
    if timestamp is None:
        return '-'
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).strftime('%Y-%m-%d %H:%M:%SZ')


def _has_table(connection, name):
    return connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                              (name,)).fetchone() is not None


def find_account(db, email, out):
    needle = email.strip()
    if not needle or len(needle) > 320:
        raise AdminError('give a non-empty email')
    with closing(_read_only(db)) as connection:
        if not _has_table(connection, 'accounts'):
            raise AdminError(_REFUSALS['accounts_not_initialized'])
        rows = connection.execute('''SELECT a.id, a.display_name, a.status, a.created_at,
                a.email_verified_at IS NOT NULL,
                (SELECT GROUP_CONCAT(provider, ',') FROM (SELECT DISTINCT provider FROM account_identities
                    WHERE account_id=a.id ORDER BY provider))
            FROM accounts a
            WHERE lower(a.email)=lower(?) OR a.id IN (SELECT account_id FROM account_identities
                WHERE lower(provider_email)=lower(?)
                   OR (provider='password' AND lower(provider_subject)=lower(?)))
            ORDER BY a.created_at, a.id''', (needle, needle, needle)).fetchall()
    if not rows:
        out.write('No account matches that email.\n')
        return 1
    for account_id, name, status, created, verified, providers in rows:
        out.write(f'{account_id}  name={name!r}  status={status}  signs_in_with={providers or "-"}  '
                  f'email_verified={"yes" if verified else "no"}  created={_when(created)}\n')
    return 0


def _print_plan(plan, out, *, applied):
    out.write(f'Meal:      {plan.meal_id}\n')
    out.write(f'Organizer: {plan.participant_id} ({plan.participant_name!r})\n')
    out.write(f'Account:   {plan.account_id} ({plan.account_name!r})\n')
    if plan.action == 'already_linked':
        out.write('Result:    already linked; nothing to do.\n')
    elif applied:
        out.write('Result:    linked. The account now opens this meal as its organizer.\n')
    else:
        out.write('Result:    would link (dry run; nothing changed). Re-run with --confirm to apply.\n')


def _dry_run_plan(db, meal_id, account_id):
    with closing(_read_only(db)) as connection:
        connection.execute('BEGIN')
        try:
            return plan_organizer_link(connection, meal_id, account_id)
        finally:
            connection.execute('ROLLBACK')


def link_organizer(db, meal_id, account_id, confirm, out):
    # Always plan read-only first: a refusal (wrong file, unknown meal or account) must
    # never reach Authority, whose constructor migrates the schema (SPEC phase4 §4.2).
    plan = _dry_run_plan(db, meal_id, account_id)
    if not confirm or plan.action == 'already_linked':
        _print_plan(plan, out, applied=False)
        return 0
    # Receipt photos are never touched; a scratch directory keeps Authority from
    # creating a photo folder next to the database.
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as scratch:
        authority = Authority(str(db), storage_dir=scratch)
        try:
            plan = authority.admin_link_organizer(meal_id, account_id)
        finally:
            authority.close()
    _print_plan(plan, out, applied=True)
    return 0


def audit(db, account_id, limit, out):
    if not 1 <= limit <= AUDIT_MAX_LIMIT:
        raise AdminError(f'--limit must be between 1 and {AUDIT_MAX_LIMIT}')
    with closing(_read_only(db)) as connection:
        if not _has_table(connection, 'account_audit_events'):
            out.write('No audit events (the audit table does not exist yet).\n')
            return 0
        where, args = ('WHERE account_id=?', (account_id,)) if account_id else ('', ())
        rows = connection.execute(f'''SELECT created_at, event, account_id, meal_id, participant_id, detail
            FROM account_audit_events {where} ORDER BY id DESC LIMIT ?''', (*args, limit)).fetchall()
    if not rows:
        out.write('No audit events.\n')
        return 0
    for created, event, acct, meal, participant, detail in rows:
        out.write(f'{_when(created)}  {event:<24}  account={acct or "-"}  meal={meal or "-"}  '
                  f'participant={participant or "-"}  detail={detail or "-"}\n')
    return 0


def _dry_run(db, plan_of):
    with closing(_read_only(db)) as connection:
        connection.execute('BEGIN')
        try:
            return plan_of(connection)
        finally:
            connection.execute('ROLLBACK')


def _finish(out, confirm, code, compacted):
    if confirm is None:
        out.write(f'\nDry run; nothing changed. This cannot be undone. To apply, repeat with: --confirm {code}\n')
        return 0
    if compacted:
        out.write('\nDone. Backups still hold the old data.\n')
        return 0
    out.write('\nDeleted, but old content may remain in unused parts of the database file because it was busy. '
              'Run the compact command to finish.\n')
    return INCOMPLETE


def _print_rows(title, rows, out):
    out.write(f'{title}:\n')
    for table, count in rows:
        out.write(f'  {table}: {count}\n')


def _print_notion(exports, out):
    for status, page, public in exports:
        links = ' and '.join(dict.fromkeys(link for link in (page, public) if link))
        out.write(f'Notion:  export {status}: {links or "no link recorded"}. Any copy there stays until its '
                  'owner deletes it.\n')


def _photo_folder(db, photos):
    return Path(photos) if photos else db.parent / 'receipt_photos'


def _check_photo(plan, folder, missing_ok, out):
    out.write(f'Photos:  {", ".join(plan.photos) or "none"} in {folder}\n')
    if plan.photo == 'shared':
        out.write('Another meal uses the same photo file, so the file stays and only the link to it goes.\n')
    if plan.photo == 'missing' and not missing_ok:
        raise AdminError('the database names a receipt photo that is not in that folder. Check --photos. If the '
                         'file is really gone, add --photo-missing-ok')


def delete_meal(db, meal_id, photos, photo_missing_ok, confirm, out):
    folder = _photo_folder(db, photos)

    def plan_of(connection):
        return erasure.plan_meal(connection, folder, meal_id)

    plan = _dry_run(db, plan_of)
    out.write(f'Meal:    {plan.meal_id} ({"finalized" if plan.finalized else "not finalized"})\n')
    for pid, name, organizer in plan.people:
        out.write(f'Person:  {pid} ({name!r}){" organizer" if organizer else ""}\n')
    out.write(f'Seats linked to an account: {plan.linked_accounts}\n')
    _print_notion(plan.notion, out)
    _print_rows('Rows that belong to the meal', plan.rows, out)
    _check_photo(plan, folder, photo_missing_ok, out)
    compacted = None
    if confirm is not None:
        compacted = erasure.erase(db, plan_of, erasure.delete_meal_rows, confirm, photo_dir=folder)
    return _finish(out, confirm, erasure.plan_code(plan, db, folder), compacted)


def delete_photo(db, meal_id, photos, photo_missing_ok, confirm, out):
    folder = _photo_folder(db, photos)

    def plan_of(connection):
        return erasure.plan_photo(connection, folder, meal_id)

    plan = _dry_run(db, plan_of)
    out.write(f'Meal:    {plan.meal_id} ({"finalized" if plan.finalized else "not finalized"})\n')
    _print_notion(plan.notion, out)
    _check_photo(plan, folder, photo_missing_ok, out)
    out.write('Kept: the meal, its items and everyone in it.\n')
    compacted = None
    if confirm is not None:
        compacted = erasure.erase(db, plan_of, erasure.delete_photo_row, confirm, photo_dir=folder)
    return _finish(out, confirm, erasure.plan_code(plan, db, folder), compacted)


def delete_account(db, account_id, keep_meals, confirm, out):
    def plan_of(connection):
        return erasure.plan_account(connection, account_id)

    plan = _dry_run(db, plan_of)
    out.write(f'Account: {plan.account_id} ({plan.name!r})\n')
    for meal, pid, organizer, linked in plan.seats:
        out.write(f'Meal:    {meal} as {pid}{" (organizer)" if organizer else ""}'
                  f'{"" if linked else " (seat no longer linked)"}\n')
    _print_rows('Rows that belong to the account', plan.rows, out)
    if plan.seats:
        out.write("\nThese meals keep this person's name and any payment details or transfer screenshots they "
                  'added, and a meal they organize may be left with nobody who can open it. Handle each one first with delete-meal or remove-diner.\n')
        if confirm is not None and not keep_meals:
            raise AdminError('this person is still in the meals above. Handle those first, then add --keep-meals for '
                             'any that stay')
    compacted = None
    if confirm is not None:
        compacted = erasure.erase(db, plan_of, erasure.delete_account_rows, confirm)
    return _finish(out, confirm, erasure.plan_code(plan, db), compacted)


def remove_diner(db, meal_id, diner_id, confirm, out):
    def plan_of(connection):
        return erasure.plan_diner(connection, meal_id, diner_id)

    plan = _dry_run(db, plan_of)
    out.write(f'Meal:    {plan.meal_id}\n')
    out.write(f'Diner:   {plan.participant_id} ({plan.name!r}) becomes {plan.new_name!r}\n')
    out.write(f'Join requests renamed: {plan.join_requests}\n')
    out.write(f'Notes and reasons they typed, cleared: {plan.typed_texts}\n')
    out.write(f'Stored requests with that text, cleared: {plan.stored_commands}\n')
    out.write(f'Their payment details and QR code, deleted: {"yes" if plan.payment_details else "none stored"}\n')
    out.write(f'Transfer screenshots they sent or were sent, deleted: {plan.transfer_screenshots or "none stored"}\n')
    out.write('Kept: their share of the bill and the recorded payments.\n')
    out.write('Check yourself: their name can also be in the meal ID, the receipt photo, item and charge names, '
              'and notes typed by other people.\n')
    if plan.linked_account:
        out.write('An account is still linked to this seat. Use delete-account to remove it.\n')
    if plan.open_session:
        out.write('Their device can still open this meal until its session expires.\n')
    _print_notion(plan.notion, out)
    compacted = None
    if confirm is not None:
        compacted = erasure.erase(db, plan_of, erasure.remove_diner_rows, confirm)
    return _finish(out, confirm, erasure.plan_code(plan, db), compacted)


def compact(db, out):
    # Plan-free, so check the file is ours before opening it for writing.
    with closing(_read_only(db)) as connection:
        if not _has_table(connection, 'meals'):
            raise AdminError('this is not a SettleTable database')
    if erasure.compact_file(db):
        out.write('Done. Deleted content is cleared from the database file.\n')
        return 0
    out.write('The database was busy. Try again, or stop the app first.\n')
    return INCOMPLETE


def _parser():
    parser = argparse.ArgumentParser(prog='python -m settletable.admin',
                                     description='Offline SettleTable account administration.')
    commands = parser.add_subparsers(dest='command', required=True)

    find = commands.add_parser('find-account', help='look up accounts by email (read-only)')
    find.add_argument('--db', required=True)
    find.add_argument('--email', required=True)

    link = commands.add_parser('link-organizer',
                               help="link a meal's organizer seat to an account (dry run unless --confirm)")
    link.add_argument('--db', required=True)
    link.add_argument('--meal', required=True)
    link.add_argument('--account', required=True)
    link.add_argument('--confirm', action='store_true', help='apply the link; without it nothing changes')

    log = commands.add_parser('audit', help='show recent account security events (read-only)')
    log.add_argument('--db', required=True)
    log.add_argument('--account')
    log.add_argument('--limit', type=int, default=AUDIT_DEFAULT_LIMIT)

    account = commands.add_parser('delete-account', help='permanently delete an account (dry run unless --confirm)')
    account.add_argument('--db', required=True)
    account.add_argument('--account', required=True)
    account.add_argument('--keep-meals', action='store_true', help='leave the meals this account is linked to')
    account.add_argument('--confirm', metavar='CODE', help='the code printed by the dry run')

    for name, what in (('delete-meal', 'a meal and its photo'), ('delete-photo', "only a meal's receipt photo")):
        meal = commands.add_parser(name, help=f'permanently delete {what} (dry run unless --confirm)')
        meal.add_argument('--db', required=True)
        meal.add_argument('--meal', required=True)
        meal.add_argument('--photos', help='receipt photo folder (default: receipt_photos next to the database)')
        meal.add_argument('--photo-missing-ok', action='store_true', help='the recorded photo file is already gone')
        meal.add_argument('--confirm', metavar='CODE', help='the code printed by the dry run')

    diner = commands.add_parser('remove-diner',
                                help="permanently remove a person's name from a meal (dry run unless --confirm)")
    diner.add_argument('--db', required=True)
    diner.add_argument('--meal', required=True)
    diner.add_argument('--diner', required=True)
    diner.add_argument('--confirm', metavar='CODE', help='the code printed by the dry run')

    shrink = commands.add_parser('compact', help='clear deleted content from unused parts of the database file')
    shrink.add_argument('--db', required=True)
    return parser


def main(argv=None, out=None, err=None):
    out = out or sys.stdout
    err = err or sys.stderr
    args = _parser().parse_args(argv)
    try:
        db = _existing_db(args.db)
        if args.command == 'find-account':
            return find_account(db, args.email, out)
        if args.command == 'link-organizer':
            return link_organizer(db, args.meal, args.account, args.confirm, out)
        if args.command == 'delete-account':
            return delete_account(db, args.account, args.keep_meals, args.confirm, out)
        if args.command == 'delete-meal':
            return delete_meal(db, args.meal, args.photos, args.photo_missing_ok, args.confirm, out)
        if args.command == 'delete-photo':
            return delete_photo(db, args.meal, args.photos, args.photo_missing_ok, args.confirm, out)
        if args.command == 'remove-diner':
            return remove_diner(db, args.meal, args.diner, args.confirm, out)
        if args.command == 'compact':
            return compact(db, out)
        return audit(db, args.account, args.limit, out)
    except AuthorityError as error:
        err.write(f'Refused ({error.code}): {_REFUSALS.get(error.code, "the operation failed")}\n')
        return 1
    except AdminError as error:
        err.write(f'Error: {error}\n')
        return 1
    except sqlite3.Error:
        err.write('Error: the database could not be read (is it busy, locked or not a SettleTable database?)\n')
        return 1
    except OSError as error:
        err.write(f'Error: {error.strerror or "the file could not be opened"}\n')
        return 1


if __name__ == '__main__':
    sys.exit(main())
