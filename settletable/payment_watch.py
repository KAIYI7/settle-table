"""Counting TNG payments between friends (payback mode); disabled without explicit config.

Everyone pays the organizer their full share. For each amount somebody owes, the organizer can ask an
operator-run experimental bridge to count the payments of that amount which the organizer's own phone
sees. A count is never a payment: it has no payer, and this module never writes a contribution, report
or transfer. Only a person who checked the name in TNG confirms one, with the ordinary commands.

One watch belongs to one amount of one meal, not to a diner, because equal payments cannot be told
apart. It ends on the bridge after 24 hours; the organizer may then start another round, which counts
from zero. Details: docs/checkout-demo.md, "Payback mode".
"""
import json
import threading
import time
import uuid

from .authority import _id, _require, _verifier
from .checkout_demo import (EVIDENCE_MODE, STATUS_READ_BUDGET_SECONDS, CheckoutDemoClient, _epoch, _finalize_basis,
                            _timestamp, _transaction, canonical_uuid, current_settlement)

PURPOSE = 'payment-watch-v1'
WATCH_PATH = '/api/integrations/watches/'
WATCH_FIELDS = frozenset({'reference', 'watchId', 'amountMinor', 'status', 'seen', 'unclear', 'createdAt',
                          'expiresAt', 'evidenceMode'})
# Refusals that create nothing. Asking again repeats the identical request.
REFUSALS = frozenset({'SAME_AMOUNT_HELD', 'REQUEST_CAPACITY'})
MAX_AMOUNT_SEN = 1_000_000  # the bridge's own limit
MAX_ROUNDS = 20
ELSEWHERE_SECONDS = 7 * 86_400  # how long another meal with the same amount blurs a count
_wire_slot = threading.Lock()
_COLUMNS = ('amount_sen', 'round', 'receiver_id', 'reference', 'asked_at', 'state', 'reason', 'watch_id', 'started_at',
            'ends_at', 'seen', 'unclear', 'checked_at')


def watch_reference(namespace, meal_id, finalize_actor_id, finalize_command_id, receiver_id, amount_sen, round_no):
    name = json.dumps([PURPOSE, meal_id, finalize_actor_id, finalize_command_id, receiver_id, amount_sen, round_no],
                      ensure_ascii=True, separators=(',', ':'))
    return str(uuid.uuid5(uuid.UUID(namespace), name))


def validate_watch(data):
    """The bridge's answer is an exact allowlist."""
    if type(data) is not dict or set(data) != WATCH_FIELDS:
        raise ValueError('invalid_watch_response')
    canonical_uuid(data['reference'])
    canonical_uuid(data['watchId'])
    if (type(data['amountMinor']) is not int or not 1 <= data['amountMinor'] <= MAX_AMOUNT_SEN
            or any(type(data[k]) is not int or not 0 <= data[k] <= 1_000_000 for k in ('seen', 'unclear'))
            or data['status'] not in ('WATCHING', 'ENDED') or data['evidenceMode'] != EVIDENCE_MODE):
        raise ValueError('invalid_watch_response')
    _timestamp(data['createdAt'])
    _timestamp(data['expiresAt'])
    return data


class PaymentWatchClient(CheckoutDemoClient):
    """The checkout demo's direct client, for the watch route."""
    path = WATCH_PATH

    def _success(self, payload):
        return {'watch': validate_watch(payload)}

    def _refusals(self, method):
        return REFUSALS | {'REFERENCE_CONFLICT'} if method == 'PUT' else frozenset({'REFERENCE_NOT_FOUND'})


def _context(authority, credential, meal_id, config):
    """Authorize the organizer, who is also the person paid, and read what is owed and watched."""
    _id(meal_id)
    db = authority._db
    actor, organizer = authority._authenticate(_verifier(credential), meal_id)
    _require(bool(organizer), 'forbidden')
    state = json.loads(db.execute('SELECT state FROM meals WHERE id=?', (meal_id,)).fetchone()[0])
    _require(state['calculation'] is not None, 'meal_not_finalized')
    basis = _finalize_basis(authority, meal_id, state)
    settlement = current_settlement(authority, meal_id, state)
    owing = {}
    for transfer in settlement.suggested_transfers:
        if transfer.receiver_id == actor:
            owing.setdefault(transfer.amount_sen, []).append(transfer.sender_id)
    rows = {}
    for values in db.execute(f'SELECT {",".join(_COLUMNS)} FROM payment_watches WHERE meal_id=? ORDER BY amount_sen,round',
                             (meal_id,)):
        row = dict(zip(_COLUMNS, values))
        _require(row['receiver_id'] == actor and row['reference'] == watch_reference(
            config.namespace, meal_id, *basis, actor, row['amount_sen'], row['round']), 'payment_watch_conflict')
        rows[row['amount_sen']] = row  # only the latest round of an amount matters
    creditors = {b.participant_id for b in settlement.outstanding_net_balances if b.outstanding_net_balance_sen > 0}
    # Only then does one confirmed payment leave every other diner's amount as it is.
    available = settlement.unfunded_blocker_sen == 0 and creditors == {actor}
    return {'meal_id': meal_id, 'actor': actor, 'basis': basis, 'owing': owing, 'rows': rows, 'available': available}


def _startable(ctx):
    """The amounts owed now that have no running watch."""
    if not ctx['available']:
        return []
    out = []
    for amount in sorted(ctx['owing']):
        row = ctx['rows'].get(amount)
        if amount <= MAX_AMOUNT_SEN and (row is None or row['state'] in ('ASKED', 'REFUSED')
                                         or row['state'] in ('ENDED', 'STOPPED') and row['round'] < MAX_ROUNDS):
            out.append(amount)
    return out


def _projection(authority, ctx, checks=None, last_check=None, retry_after=None):
    """What the organizer sees. ``confirmed``: payments of exactly this amount to the organizer, from
    anyone, recorded since the watch began and not reversed. The rest of ``seen`` is still to be checked."""
    db, watches = authority._db, []
    for amount, row in sorted(ctx['rows'].items()):
        # The bridge's own start, once known: a request can reach it long before or after its answer reaches us.
        since = _epoch(row['started_at']) if row['started_at'] else row['asked_at']
        confirmed = db.execute('''SELECT COUNT(*) FROM peer_transfers WHERE meal_id=? AND receiver_id=? AND amount_sen=?
            AND status='confirmed' AND created_at>=?''', (ctx['meal_id'], ctx['actor'], amount, since)).fetchone()[0]
        # Another meal lately had the same amount: a payment may belong to that one.
        elsewhere = db.execute('''SELECT 1 FROM payment_watches WHERE meal_id<>? AND amount_sen=? AND asked_at>=?
            LIMIT 1''', (ctx['meal_id'], amount, authority._now() - ELSEWHERE_SECONDS)).fetchone()
        seen = row['seen'] or 0
        watches.append({
            'amount_sen': amount, 'round': row['round'], 'state': row['state'], 'reason': row['reason'],
            'started_at': row['started_at'], 'ends_at': row['ends_at'], 'checked_at': row['checked_at'],
            'seen': seen, 'unclear': row['unclear'] or 0, 'confirmed': confirmed, 'to_check': max(0, seen - confirmed),
            'owing': ctx['owing'].get(amount, []), 'elsewhere': elsewhere is not None,
            'fresh': (checks or {}).get(amount) is True})
    return {'available': ctx['available'], 'startable': _startable(ctx), 'watches': watches,
            'last_check': last_check, 'retry_after': retry_after}


def _update(authority, ctx, row, **values):
    authority._db.execute(f'UPDATE payment_watches SET {",".join(f"{k}=?" for k in values)} WHERE meal_id=? AND reference=?',
                          (*values.values(), ctx['meal_id'], row['reference']))
    row.update(values)


def _apply(authority, ctx, row, observation):
    """Store one bridge answer. Returns whether the bridge answered."""
    if 'transport' in observation:
        return False
    now = authority._now()
    data, code = observation.get('watch'), observation.get('error')
    if data is not None:
        if (data['reference'] != row['reference'] or data['amountMinor'] != row['amount_sen']
                or row['watch_id'] not in (None, data['watchId'])):
            _update(authority, ctx, row, state='STOPPED', reason='MISMATCH', checked_at=now)
        else:
            _update(authority, ctx, row, state=data['status'], reason=None, watch_id=data['watchId'],
                    started_at=data['createdAt'], ends_at=data['expiresAt'], seen=data['seen'], unclear=data['unclear'],
                    checked_at=now)
    elif row['watch_id'] is not None:
        # The bridge does not know its own watch any more, so earlier payments are missing from any count.
        _update(authority, ctx, row, state='STOPPED', reason='LOST', checked_at=now)
    elif code in REFUSALS:
        _update(authority, ctx, row, state='REFUSED', reason=code, checked_at=now)
    elif code == 'REFERENCE_NOT_FOUND':
        # The start never reached the bridge.
        _update(authority, ctx, row, state='REFUSED', reason='NOT_STARTED', checked_at=now)
    elif code == 'REFERENCE_CONFLICT':
        _update(authority, ctx, row, state='STOPPED', reason='MISMATCH', checked_at=now)
    return True


def _exchange(authority, credential, meal_id, config, client, method, rows):
    """One request per watch, each stored in its own short transaction. Stops at the first silence."""
    checks, retry, deadline = {}, None, time.monotonic() + STATUS_READ_BUDGET_SECONDS
    for sent in rows:
        if time.monotonic() >= deadline:
            break
        _require(not authority._db.in_transaction, 'storage_error')
        observation = client.request(method, sent['reference'], sent['amount_sen'])
        retry = observation.get('retry_after') or retry

        def store():
            ctx = _context(authority, credential, meal_id, config)  # access is checked again
            row = ctx['rows'].get(sent['amount_sen'])
            _require(row is not None and row['reference'] == sent['reference'], 'payment_watch_conflict')
            return _apply(authority, ctx, row, observation)
        checks[sent['amount_sen']] = _transaction(authority, True, store, 'observation')
        if not checks[sent['amount_sen']]:
            break
    complete = len(checks) == len(rows) and all(checks.values())
    return _transaction(authority, False, lambda: _projection(
        authority, _context(authority, credential, meal_id, config), checks, 'OK' if complete else 'UNAVAILABLE', retry), 'read')


def watch_status(authority, credential, meal_id, config, client):
    """Organizer read: at most one GET per watch that is still open or whose start got no answer."""
    def read(last_check=None, retry_after=None):
        def body():
            ctx = _context(authority, credential, meal_id, config)
            open_rows = [dict(r) for r in ctx['rows'].values() if r['state'] in ('ASKED', 'WATCHING')]
            return open_rows, _projection(authority, ctx, None, last_check, retry_after)
        return _transaction(authority, False, body, 'read')
    if not _wire_slot.acquire(blocking=False):
        return read('BUSY', 2)[1]
    try:
        rows, shown = read()
        return _exchange(authority, credential, meal_id, config, client, 'GET', rows) if rows else shown
    finally:
        _wire_slot.release()


def start_watching(authority, credential, meal_id, config, client):
    """Organizer action: one watch for every amount owed now that has none. The server picks the amounts."""
    def freeze():
        ctx = _context(authority, credential, meal_id, config)
        amounts = _startable(ctx)
        _require(bool(amounts), 'payment_watch_not_available')
        rows = []
        for amount in amounts:
            row, now = ctx['rows'].get(amount), authority._now()
            if row is not None and row['state'] in ('ASKED', 'REFUSED'):
                # An unanswered start may have reached the bridge: its beginning stays. A refused one did not.
                _update(authority, ctx, row, state='ASKED', reason=None,
                        asked_at=now if row['state'] == 'REFUSED' else row['asked_at'])
            else:
                round_no = 1 if row is None else row['round'] + 1
                row = {'amount_sen': amount, 'reference': watch_reference(config.namespace, meal_id, *ctx['basis'],
                                                                         ctx['actor'], amount, round_no)}
                # Written before any byte is sent, so a lost answer can be found again.
                authority._db.execute('''INSERT INTO payment_watches (meal_id,amount_sen,round,receiver_id,reference,
                    asked_at,state) VALUES (?,?,?,?,?,?,'ASKED')''',
                    (meal_id, amount, round_no, ctx['actor'], row['reference'], now))
            rows.append(dict(row))
        return rows
    busy = not _wire_slot.acquire(blocking=False)
    try:
        refused = {'retry_after': 2} if busy else client.admission()
        if refused is not None:
            # Nothing would be sent, so nothing is stored either. A refusal is still reported.
            def look():
                ctx = _context(authority, credential, meal_id, config)
                _require(bool(_startable(ctx)), 'payment_watch_not_available')
                return _projection(authority, ctx, None, 'BUSY' if busy else 'UNAVAILABLE', refused.get('retry_after'))
            return _transaction(authority, False, look, 'read')
        rows = _transaction(authority, True, freeze, 'intent')
        return _exchange(authority, credential, meal_id, config, client, 'PUT', rows)
    finally:
        if not busy:
            _wire_slot.release()


def watch_snapshot(authority, credential, meal_id):
    """Snapshot fields for everyone in the meal: which amounts are watched and until when. Never a count."""
    def body():
        authority._authenticate(_verifier(credential), meal_id)
        now = authority._now()
        return {'payback_enabled': True, 'watched_amounts': [
            {'receiver_id': receiver, 'amount_sen': amount, 'ends_at': ends_at} for receiver, amount, ends_at in authority._db.execute(
                "SELECT receiver_id,amount_sen,ends_at FROM payment_watches WHERE meal_id=? AND state='WATCHING' ORDER BY amount_sen",
                (meal_id,)) if now < _epoch(ends_at)]}
    return authority._run_read(body)
