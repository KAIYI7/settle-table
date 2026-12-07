"""Offline host-level account administration (.scratch/account-phase4/SPEC.md §4).

Run on the host against the database file, never over HTTP:

    python -m settletable.admin find-account   --db PATH --email EMAIL
    python -m settletable.admin link-organizer --db PATH --meal MEAL_ID --account ACCOUNT_ID [--confirm]
    python -m settletable.admin audit          --db PATH [--account ACCOUNT_ID] [--limit N]

``link-organizer`` is a read-only dry run unless ``--confirm`` is given. Nothing here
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

from .authority import Authority, AuthorityError, plan_organizer_link

AUDIT_DEFAULT_LIMIT = 50
AUDIT_MAX_LIMIT = 1000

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
    for account_id, name, status, created, providers in rows:
        out.write(f'{account_id}  name={name!r}  status={status}  signs_in_with={providers or "-"}  '
                  f'created={_when(created)}\n')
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
