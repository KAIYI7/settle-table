"""Irreversible erasure for deletion requests (.scratch/data-deletion/SPEC.md).

Host-only: ``settletable.admin`` is the one caller and the web application never imports
this module. Functions work on a connection the caller opened, inside the caller's
transaction, except ``erase`` and ``compact_file``, which own theirs.
"""
from contextlib import closing
from dataclasses import asdict, dataclass
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import time

from . import identity
from .authority import (_AUDIT_EVENTS, _PHOTO_NAME, _PHOTO_TMP_NAME, _id, _photo_file_prefix, _wire,
                        AuthorityError, hidden_diner_digest, past_diners, removed_diner_name)

_DIGEST_DOMAIN = b'settletable-command-digest-v1\0'
_TYPED_KEYS = ('note', 'reason')


def _require(condition, code):
    if not condition:
        raise AuthorityError(code)


@dataclass(frozen=True, slots=True)
class MealPlan:
    meal_id: str
    finalized: bool
    people: tuple          # (participant_id, name, is_organizer)
    rows: tuple            # (table, count)
    photos: tuple          # filenames that will be deleted, the recorded photo last
    photo: str             # the recorded photo: 'none', 'found', 'missing' or 'shared' with another meal
    notion: tuple          # (status, page link, public link)
    linked_accounts: int


@dataclass(frozen=True, slots=True)
class PhotoPlan:
    meal_id: str
    finalized: bool
    photos: tuple
    photo: str
    notion: tuple


@dataclass(frozen=True, slots=True)
class AccountPlan:
    account_id: str
    name: str
    rows: tuple
    seats: tuple           # (meal_id, participant_id, is_organizer, still_linked)


@dataclass(frozen=True, slots=True)
class DinerPlan:
    meal_id: str
    participant_id: str
    name: str
    new_name: str
    join_requests: int
    typed_texts: int
    stored_commands: int
    payment_details: bool
    transfer_screenshots: int
    linked_account: bool
    open_session: bool
    notion: tuple


def plan_code(plan, *places):
    """Short digest of everything the operator was shown; ``--confirm`` must repeat it.

    ``places`` are the database file and photo folder, so a code from a rehearsal copy or
    another folder does not work here."""
    body = json.dumps([type(plan).__name__, asdict(plan), [str(Path(p).resolve()) for p in places]],
                      sort_keys=True).encode('utf-8')
    return hashlib.sha256(body).hexdigest()[:8]


def _quote(name):
    return '"' + name.replace('"', '""') + '"'


def _tables_with(db, column):
    tables = [row[0] for row in db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
    return [t for t in tables if column in {row[1] for row in db.execute(f'PRAGMA table_info({_quote(t)})')}]


def _has_table(db, name):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _counts(db, column, value):
    rows = []
    for table in _tables_with(db, column):
        count = db.execute(f'SELECT COUNT(*) FROM {_quote(table)} WHERE {column}=?', (value,)).fetchone()[0]
        if count:
            rows.append((table, count))
    return tuple(rows)


# Payment callbacks carry no meal, only the payment ID that the meal's simulation learned.
_MEAL_EVENTS = '''FROM payment_simulation_events WHERE payment_id IN
    (SELECT payment_id FROM payment_simulations WHERE meal_id=? AND payment_id IS NOT NULL)'''


def _meal_events(db, meal_id):
    if not (_has_table(db, 'payment_simulation_events') and _has_table(db, 'payment_simulations')):
        return 0
    return db.execute(f'SELECT COUNT(*) {_MEAL_EVENTS}', (meal_id,)).fetchone()[0]


def _notion(db, meal_id):
    if not _has_table(db, 'notion_exports'):
        return ()
    return tuple(db.execute("""SELECT status, page_url, COALESCE(public_url, '') FROM notion_exports
        WHERE meal_id=? ORDER BY finalized_revision""", (meal_id,)).fetchall())


def _finalized(db, meal_id):
    _require(_has_table(db, 'meals'), 'meal_not_found')
    row = db.execute('SELECT state FROM meals WHERE id=?', (meal_id,)).fetchone()
    _require(row is not None, 'meal_not_found')
    return json.loads(row[0]).get('calculation') is not None


def _linked_accounts(db, meal_id):
    """Accounts with a seat in this meal, unlinked ones too."""
    if not _has_table(db, 'account_hidden_diners'):
        return []
    return [row[0] for row in db.execute('SELECT account_id FROM account_meal_memberships WHERE meal_id=?', (meal_id,))]


def _forget_hidden_names(db, account_ids):
    """Drop hidden-name digests that match nobody left in the account's meals (SPEC recent-diners H3)."""
    for account_id in account_ids:
        kept = {hidden_diner_digest(account_id, key) for key in past_diners(db, account_id, meals=-1)}
        for (digest,) in db.execute('SELECT name_digest FROM account_hidden_diners WHERE account_id=?',
                                    (account_id,)).fetchall():
            if digest not in kept:
                db.execute('DELETE FROM account_hidden_diners WHERE account_id=? AND name_digest=?',
                           (account_id, digest))


# --- delete-meal and delete-photo ---

def _file_prefix(name):
    """The meal part of ``<meal>_<16 hex>.<ext>`` or ``<meal>_<16 hex>_<8 hex>.tmp``."""
    return name.rsplit('_', 2 if name.endswith('.tmp') else 1)[0].lower()


def _meal_photos(db, photo_dir, meal_id):
    """(files to delete, state of the recorded photo as in ``MealPlan.photo``).

    Names are compared without case because Windows filenames ignore it."""
    recorded = {row[0] for row in db.execute('SELECT filename FROM receipt_photos WHERE meal_id=?', (meal_id,))}
    _require(all(Path(name).name == name and name not in ('', '.', '..') for name in recorded), 'storage_error')
    others = {row[0].lower() for row in db.execute('SELECT filename FROM receipt_photos WHERE meal_id!=?',
                                                   (meal_id,))}
    prefix = _photo_file_prefix(meal_id).lower()
    # Two meal ids can map to one file prefix; then only the recorded file is surely this meal's.
    shared = any(_photo_file_prefix(row[0]).lower() == prefix
                 for row in db.execute('SELECT id FROM meals WHERE id!=?', (meal_id,)))
    try:
        with os.scandir(photo_dir) as entries:
            present = [entry.name for entry in entries if entry.is_file(follow_symlinks=False)]
    except FileNotFoundError:
        present = []
    wanted = {name.lower() for name in recorded}
    found = set()
    for name in present:
        ours = _PHOTO_NAME.fullmatch(name) or _PHOTO_TMP_NAME.fullmatch(name)
        leftover = ours is not None and not shared and _file_prefix(name) == prefix
        if (name.lower() in wanted or leftover) and name.lower() not in others:
            found.add(name)
    if not wanted:
        photo = 'none'
    elif wanted - {name.lower() for name in present}:
        photo = 'missing'
    else:
        photo = 'shared' if wanted & others else 'found'
    return tuple(sorted(found, key=lambda name: (name.lower() in wanted, name))), photo


def plan_meal(db, photo_dir, meal_id):
    _id(meal_id)
    finalized = _finalized(db, meal_id)
    people = tuple((pid, name, bool(organizer)) for pid, name, organizer in db.execute(
        'SELECT id, name, organizer FROM participants WHERE meal_id=? ORDER BY organizer DESC, id', (meal_id,)))
    photos, photo = _meal_photos(db, photo_dir, meal_id)
    linked = 0
    if _has_table(db, 'account_meal_memberships'):
        linked = db.execute('SELECT COUNT(*) FROM account_meal_memberships WHERE meal_id=? AND revoked=0',
                            (meal_id,)).fetchone()[0]
    rows = _counts(db, 'meal_id', meal_id)
    events = _meal_events(db, meal_id)
    if events:
        rows += (('payment_simulation_events', events),)
    return MealPlan(meal_id, finalized, people, rows, photos, photo,
                    _notion(db, meal_id), linked)


def delete_meal_rows(db, plan):
    accounts = _linked_accounts(db, plan.meal_id)
    if _meal_events(db, plan.meal_id):  # before the simulations that name their payments
        db.execute(f'DELETE {_MEAL_EVENTS}', (plan.meal_id,))
    for table in _tables_with(db, 'meal_id'):
        if table == 'account_audit_events':
            db.execute('UPDATE account_audit_events SET meal_id=NULL, participant_id=NULL WHERE meal_id=?',
                       (plan.meal_id,))
        else:
            db.execute(f'DELETE FROM {_quote(table)} WHERE meal_id=?', (plan.meal_id,))
    db.execute('DELETE FROM meals WHERE id=?', (plan.meal_id,))
    _forget_hidden_names(db, accounts)
    _require(not _counts(db, 'meal_id', plan.meal_id), 'storage_error')
    _record(db, 'admin_deleted_meal')


def plan_photo(db, photo_dir, meal_id):
    _id(meal_id)
    finalized = _finalized(db, meal_id)
    photos, photo = _meal_photos(db, photo_dir, meal_id)
    _require(photos or photo != 'none', 'no_photo')
    return PhotoPlan(meal_id, finalized, photos, photo, _notion(db, meal_id))


def delete_photo_row(db, plan):
    db.execute('DELETE FROM receipt_photos WHERE meal_id=?', (plan.meal_id,))
    _record(db, 'admin_deleted_photo', plan.meal_id)


# --- delete-account ---

def plan_account(db, account_id):
    _id(account_id)
    _require(_has_table(db, 'accounts'), 'accounts_not_initialized')
    row = db.execute('SELECT display_name FROM accounts WHERE id=?', (account_id,)).fetchone()
    _require(row is not None, 'account_not_found')
    # Unlinked seats count too: the person's name is still in those meals, and this row is the
    # only thing that says so.
    seats = tuple((meal, pid, bool(organizer), not revoked) for meal, pid, organizer, revoked in db.execute(
        '''SELECT m.meal_id, m.participant_id, p.organizer, m.revoked FROM account_meal_memberships m
           JOIN participants p ON p.meal_id=m.meal_id AND p.id=m.participant_id
           WHERE m.account_id=? ORDER BY m.meal_id''', (account_id,)))
    return AccountPlan(account_id, row[0], _counts(db, 'account_id', account_id), seats)


def delete_account_rows(db, plan):
    emails = {row[0] for row in db.execute('''SELECT email FROM accounts WHERE id=?
        UNION SELECT provider_email FROM account_identities WHERE account_id=?
        UNION SELECT provider_subject FROM account_identities WHERE account_id=? AND provider='password' ''',
        (plan.account_id,) * 3) if row[0]}
    for email in emails:
        db.execute('DELETE FROM account_login_throttle WHERE key=?', (identity.login_throttle_key(email.lower()),))
    for table in _tables_with(db, 'account_id'):
        db.execute(f'DELETE FROM {_quote(table)} WHERE account_id=?', (plan.account_id,))
    db.execute('DELETE FROM accounts WHERE id=?', (plan.account_id,))
    _require(not _counts(db, 'account_id', plan.account_id), 'storage_error')
    _record(db, 'admin_deleted_account')


# --- remove-diner ---

# (table, text column, column naming who typed it)
_TYPED = (
    ('payer_contributions', 'reversal_reason', 'reversed_by'),
    ('peer_transfers', 'reversal_reason', 'reversed_by'),
    ('pending_contributions', 'rejection_reason', 'resolved_by'),
    ('pending_transfers', 'note', 'created_by'),
    ('pending_transfers', 'rejection_reason', 'resolved_by'),
)


def _typed_rows(db, meal_id, participant_id):
    """(table, column, rowid) of every note or reason this person typed."""
    found = set()
    for table, column, author in _TYPED:
        found.update((table, column, row[0]) for row in db.execute(
            f'SELECT rowid FROM {table} WHERE meal_id=? AND {author}=? AND {column} IS NOT NULL',
            (meal_id, participant_id)))
    # Confirming a reported payment copies the reporter's note into a row the confirmer created,
    # so the reporter is the author whenever there is a report.
    found.update(('peer_transfers', 'note', row[0]) for row in db.execute(
        '''SELECT t.rowid FROM peer_transfers t LEFT JOIN pending_transfers p
           ON p.meal_id=t.meal_id AND p.transfer_id=t.transfer_id
           WHERE t.meal_id=? AND COALESCE(p.created_by, t.created_by)=? AND t.note IS NOT NULL''',
        (meal_id, participant_id)))
    return sorted(found)


def _typed_commands(db, meal_id, participant_id):
    """(command_id, body without the typed text) for this person's stored requests."""
    found = []
    for command_id, body in db.execute(
            'SELECT command_id, body FROM commands WHERE meal_id=? AND participant_id=? ORDER BY command_id',
            (meal_id, participant_id)):
        data = json.loads(body)
        keys = [key for key in _TYPED_KEYS if data.get(key) is not None]
        if keys:
            found.append((command_id, _wire({**data, **dict.fromkeys(keys)})))
    return found


# Waiting reports this person sent or is to receive: a picture sent to them can name them too.
_SCREENSHOTS = '''FROM transfer_screenshots WHERE meal_id=? AND report_id IN
    (SELECT report_id FROM pending_transfers WHERE meal_id=? AND ? IN (sender_id, receiver_id))'''


def plan_diner(db, meal_id, participant_id):
    _id(meal_id)
    _id(participant_id)
    _finalized(db, meal_id)
    row = db.execute('SELECT name FROM participants WHERE meal_id=? AND id=?', (meal_id, participant_id)).fetchone()
    _require(row is not None, 'diner_not_found')
    new_name = removed_diner_name(participant_id)
    requests = db.execute('''SELECT COUNT(*) FROM join_requests
        WHERE meal_id=? AND participant_id=? AND display_name!=?''', (meal_id, participant_id, new_name)).fetchone()[0]
    pay = _has_table(db, 'payment_details') and db.execute(
        'SELECT 1 FROM payment_details WHERE meal_id=? AND participant_id=?',
        (meal_id, participant_id)).fetchone() is not None
    screenshots = 0
    if _has_table(db, 'transfer_screenshots'):
        screenshots = db.execute(f'SELECT COUNT(*) {_SCREENSHOTS}', (meal_id, meal_id, participant_id)).fetchone()[0]
    linked = _has_table(db, 'account_meal_memberships') and db.execute(
        'SELECT 1 FROM account_meal_memberships WHERE meal_id=? AND participant_id=? AND revoked=0',
        (meal_id, participant_id)).fetchone() is not None
    session = db.execute('SELECT 1 FROM sessions WHERE meal_id=? AND participant_id=? AND revoked=0 AND expires>?',
                         (meal_id, participant_id, time.time())).fetchone() is not None
    return DinerPlan(meal_id, participant_id, row[0], new_name, requests,
                     len(_typed_rows(db, meal_id, participant_id)),
                     len(_typed_commands(db, meal_id, participant_id)), pay, screenshots, linked, session,
                     _notion(db, meal_id))


def remove_diner_rows(db, plan):
    key = (plan.meal_id, plan.participant_id)
    db.execute('UPDATE participants SET name=? WHERE meal_id=? AND id=?', (plan.new_name, *key))
    db.execute('UPDATE join_requests SET display_name=? WHERE meal_id=? AND participant_id=?', (plan.new_name, *key))
    if plan.payment_details:
        db.execute('DELETE FROM payment_details WHERE meal_id=? AND participant_id=?', key)
    if plan.transfer_screenshots:
        db.execute(f'DELETE {_SCREENSHOTS}', (plan.meal_id, *key))
    for table, column, rowid in _typed_rows(db, *key):
        db.execute(f'UPDATE {table} SET {column}=NULL WHERE rowid=?', (rowid,))
    for command_id, body in _typed_commands(db, *key):
        db.execute('UPDATE commands SET body=?, digest=? WHERE meal_id=? AND participant_id=? AND command_id=?',
                   (body, hashlib.sha256(_DIGEST_DOMAIN + body).digest(), *key, command_id))
    _forget_hidden_names(db, _linked_accounts(db, plan.meal_id))
    _require(not _typed_rows(db, *key) and not _typed_commands(db, *key), 'storage_error')
    _record(db, 'admin_removed_diner', *key)


# --- shared write path ---

def _record(db, event, meal_id=None, participant_id=None):
    _require('cli' in _AUDIT_EVENTS[event], 'storage_error')
    if _has_table(db, 'account_audit_events'):
        db.execute('''INSERT INTO account_audit_events (created_at,event,account_id,meal_id,participant_id,detail)
            VALUES (?,?,NULL,?,?,'cli')''', (time.time(), event, meal_id, participant_id))


def _triggers(db):
    return db.execute("SELECT name, sql FROM sqlite_master WHERE type='trigger' ORDER BY name").fetchall()


def _broken_links(db):
    return set(db.execute('PRAGMA foreign_key_check').fetchall())


def _open(path):
    db = sqlite3.connect(f'{Path(path).resolve().as_uri()}?mode=rw', uri=True, timeout=5.0, isolation_level=None)
    db.execute('PRAGMA foreign_keys=ON')
    db.execute('PRAGMA secure_delete=ON')
    db.execute('PRAGMA temp_store=MEMORY')  # VACUUM must not write a copy of the data to a temp folder
    return db


def erase(path, plan_of, apply, code, *, photo_dir=None, hook=None):
    """Plan again, check the confirm code, apply and commit. Returns whether the file was compacted.

    With ``photo_dir``, ``plan.photos`` are deleted from it once every database check has
    passed, just before the commit (SPEC E5). ``hook(stage)`` is for failure-injection tests."""
    hook = hook or (lambda stage: None)
    places = (path,) if photo_dir is None else (path, photo_dir)
    with closing(_open(path)) as db:
        committing = photo_gone = False
        try:
            db.execute('BEGIN IMMEDIATE')
            plan = plan_of(db)
            _require(plan_code(plan, *places) == code, 'plan_changed')
            broken = _broken_links(db)
            db.execute('PRAGMA defer_foreign_keys=ON')
            triggers = _triggers(db)
            for name, _ in triggers:
                db.execute(f'DROP TRIGGER {_quote(name)}')
            apply(db, plan)
            for _, sql in triggers:
                db.execute(sql)
            _require(_triggers(db) == triggers and _broken_links(db) <= broken, 'storage_error')
            hook('before_files')
            for name in (plan.photos if photo_dir is not None else ()):
                try:
                    (Path(photo_dir) / name).unlink(missing_ok=True)
                except OSError:
                    raise AuthorityError('photo_delete_failed') from None
                photo_gone = plan.photo == 'found' and name == plan.photos[-1]
            hook('before_commit')
            committing = True
            db.execute('COMMIT')
        except BaseException as error:
            if db.in_transaction:
                committing = False
                try:
                    db.execute('ROLLBACK')
                except sqlite3.Error:
                    pass  # closing the connection discards the transaction
            if committing:
                raise AuthorityError('erase_uncertain') from None
            if photo_gone:
                raise AuthorityError('photo_gone_meal_kept') from None
            if not isinstance(error, sqlite3.Error):
                raise
            primary = getattr(error, 'sqlite_errorcode', 0) & 255
            raise AuthorityError('busy' if primary in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
                                 else 'storage_error') from None
        return _compact(db)


def _compact(db):
    """Rewrite the file and empty the write-ahead log. False when another connection was in the way."""
    try:
        db.execute('VACUUM')
        return db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0] == 0
    except sqlite3.Error:
        return False


def compact_file(path):
    with closing(_open(path)) as db:
        return _compact(db)
