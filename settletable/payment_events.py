"""Optional receiver for KaiPay's signed simulated-payment callbacks; off without explicit config.

Callbacks are evidence only. They are stored in ``payment_simulation_events`` and nowhere
else: no bill, contribution, transfer or polled status ever changes. The state shown to a
reader is worked out from the polled status and the stored events (``with_events``).
Wire contract: https://github.com/KAIYI7/KaiPay/blob/0ec28b9045a1ec29620bdda4268649a850189030/docs/webhooks.md
"""
import base64
from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import hmac
import os
import re
import sqlite3

from .authority import AuthorityError, _require
from .payment_simulation import canonical_uuid

EVENTS_PATH = '/api/integrations/kaipay/events'
MAX_EVENT_BYTES = 4096  # KaiPay's own maximum
MAX_CLOCK_DIFFERENCE = 300
UNMATCHED_RETENTION_SECONDS = 30 * 86400
TEST_TYPE = 'webhook.test'
RESULTS = {'payment.authorized': 'AUTHORIZED', 'payment.declined': 'DECLINED', 'payment.failed': 'FAILED'}
# Data field that holds the amount of each known payment event.
_AMOUNT_FIELD = {**dict.fromkeys((*RESULTS, 'payment.captured'), 'amount_cents'),
                 'refund.completed': 'refund_amount_cents'}
_MAX_INTEGER = 9_223_372_036_854_775_807  # SQLite's largest
_CONTENT_TYPE = re.compile(r'application/json(?:[ \t]*;[ \t]*charset=(?:utf-8|"utf-8"))?', re.IGNORECASE)
_SIGNATURE = re.compile(r't=([0-9]{1,12}),kid=([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}),v1=([0-9a-f]{64})')
_TIME = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?Z')


def _secret(text):
    # 32 bytes leave two unused bits in 43 characters; only the canonical spelling is accepted.
    if not re.fullmatch(r'[A-Za-z0-9_-]{43}', text):
        raise ValueError()
    secret = base64.urlsafe_b64decode(text + '=')
    if base64.urlsafe_b64encode(secret).decode('ascii') != text + '=':
        raise ValueError()
    return secret


@dataclass(frozen=True)
class WebhookConfig:
    merchant_id: str
    keys: str = field(repr=False)  # as configured: <key UUID>:<secret>, one or two
    secrets: dict = field(init=False, repr=False, compare=False)

    def __post_init__(self):
        secrets = {}
        try:
            canonical_uuid(self.merchant_id)
            entries = self.keys.split(',')
            for entry in entries:
                kid, text = entry.split(':')
                secrets[canonical_uuid(kid)] = _secret(text)
            if len(entries) > 2 or len(secrets) != len(entries):
                raise ValueError()
        except (ValueError, TypeError, AttributeError):
            raise ValueError('invalid_webhook_configuration') from None
        object.__setattr__(self, 'secrets', secrets)

    @classmethod
    def from_env(cls):
        merchant_id, keys = (os.environ.get('SETTLETABLE_KAIPAY_WEBHOOK_' + name)
                             for name in ('MERCHANT_ID', 'KEYS'))
        if merchant_id is None and keys is None:
            return None
        return cls(merchant_id, keys)


def acceptable_content_type(value):
    return _CONTENT_TYPE.fullmatch(value) is not None


def verify_signature(config, header, body, now):
    """The key ID that signed these exact bytes within the allowed time. One code for every failure."""
    match = _SIGNATURE.fullmatch(header)
    _require(match is not None, 'invalid_signature')
    timestamp, kid, given = match.groups()
    secret = config.secrets.get(kid)
    _require(secret is not None, 'invalid_signature')
    signed = f'v1\n{kid}\n{timestamp}\n'.encode('ascii') + body
    expected = hmac.new(secret, signed, hashlib.sha256).hexdigest()
    _require(hmac.compare_digest(expected, given), 'invalid_signature')
    _require(abs(now - int(timestamp)) <= MAX_CLOCK_DIFFERENCE, 'invalid_signature')
    return kid


def challenge_proof(config, kid, challenge):
    message = f'test-v1\n{kid}\n{challenge}'.encode('ascii')
    return 'v1=' + hmac.new(config.secrets[kid], message, hashlib.sha256).hexdigest()


def _matches(pattern, value):
    return type(value) is str and re.fullmatch(pattern, value) is not None


def _payment_id(value):
    try:
        return canonical_uuid(value)
    except ValueError:
        return None


@dataclass(frozen=True, slots=True)
class Event:
    event_id: str
    merchant_id: str
    type: str
    occurred_at: str
    payment_id: str | None = None
    status: str | None = None
    amount_cents: int | None = None
    currency: str | None = None
    challenge: str | None = None


def parse_event(config, webhook_id, body):
    """Check a verified, strictly parsed body. An unknown type is kept with whatever fits."""
    try:
        event_id, kind, occurred_at, data = body['id'], body['type'], body['occurred_at'], body['data']
        canonical_uuid(event_id)
        if (webhook_id != event_id or body['merchant_id'] != config.merchant_id
                or type(body['version']) is not int or body['version'] != 1
                or not _matches(r'[a-z][a-z0-9_.]{0,63}', kind) or type(data) is not dict
                or type(occurred_at) is not str or not _TIME.fullmatch(occurred_at)):
            raise ValueError()
        datetime.fromisoformat(occurred_at)
        if kind == TEST_TYPE:
            if not _matches(r'[0-9a-f]{32}', data['challenge']):
                raise ValueError()
            return Event(event_id, config.merchant_id, kind, occurred_at, challenge=data['challenge'])
        amount = data.get(_AMOUNT_FIELD.get(kind, 'amount_cents'))
        fields = (_payment_id(data.get('payment_id')),
                  data['status'] if _matches(r'[A-Z][A-Z_]{0,39}', data.get('status')) else None,
                  amount if type(amount) is int and 0 <= amount <= _MAX_INTEGER else None,
                  data['currency'] if _matches(r'[A-Z]{3}', data.get('currency')) else None)
        if kind in _AMOUNT_FIELD and None in fields or fields[1] != RESULTS.get(kind, fields[1]):
            raise ValueError()
        return Event(event_id, config.merchant_id, kind, occurred_at, *fields)
    except (ValueError, KeyError, TypeError):
        raise AuthorityError('invalid_event') from None


def _purge(db, now):
    return db.execute('''DELETE FROM payment_simulation_events WHERE received_at<? AND (payment_id IS NULL
        OR payment_id NOT IN (SELECT payment_id FROM payment_simulations WHERE payment_id IS NOT NULL))''',
        (now - UNMATCHED_RETENTION_SECONDS,)).rowcount


def _write(authority, work):
    """One short write transaction. Every failure ends in a code that KaiPay retries."""
    attempted = False
    try:
        authority._db.execute('BEGIN IMMEDIATE')
        result = work(authority._db, authority._now())
        authority._hook('payment_event_before_commit')
        attempted = True
        authority._db.execute('COMMIT')
        authority._hook('payment_event_after_commit')
        return result
    except Exception as error:
        uncertain = attempted and authority._db is not None and not authority._db.in_transaction
        authority._rollback()
        if uncertain:
            raise AuthorityError('commit_uncertain') from None
        if isinstance(error, AuthorityError):
            raise
        if isinstance(error, sqlite3.Error):
            authority._storage_failure(error)
        raise AuthorityError('storage_error') from None


def store_event(authority, event, body):
    """Store one event once. The same event again changes nothing; other bytes under its ID are refused."""
    digest = hashlib.sha256(body).hexdigest()

    def work(db, now):
        known = db.execute('SELECT body_sha256 FROM payment_simulation_events WHERE merchant_id=? AND event_id=?',
                           (event.merchant_id, event.event_id)).fetchone()
        if known is not None:
            _require(known[0] == digest, 'event_conflict')
            return
        _purge(db, now)
        db.execute('''INSERT INTO payment_simulation_events (merchant_id,event_id,type,payment_id,status,
            amount_cents,currency,occurred_at,received_at,body_sha256) VALUES (?,?,?,?,?,?,?,?,?,?)''',
            (event.merchant_id, event.event_id, event.type, event.payment_id, event.status,
             event.amount_cents, event.currency, event.occurred_at, now, digest))
    _write(authority, work)


def purge_unmatched_events(authority):
    """Delete events older than 30 days that belong to no simulation here. Returns how many."""
    return _write(authority, _purge)


def with_events(authority, projection, config):
    """The simulation a caller was allowed to read, with its shown state worked out from both sources.

    Nothing is written. ``source`` says where a shown result comes from: ``poll``, ``callback``,
    or None when no result is shown."""
    state, basis = projection['state'], projection['basis']
    final = state in RESULTS.values()
    out = {**projection, 'source': 'poll' if final else None}
    if projection['paymentId'] is None or not (final or state in ('PENDING', 'UNEXPECTED_STATUS')):
        return out
    try:
        events = authority._db.execute('''SELECT DISTINCT type,amount_cents,currency FROM payment_simulation_events
            WHERE payment_id=? AND merchant_id=? AND type IN (?,?,?)''',
            (projection['paymentId'], config.merchant_id, *RESULTS)).fetchall()
    except sqlite3.Error as error:
        authority._storage_failure(error)
    if not events:
        return out
    results = {RESULTS[kind] for kind, _, _ in events}
    basis_matches = all(event[1:] == (basis['amountCents'], basis['currency']) for event in events)
    if not basis_matches or len(results) > 1 or (final and state not in results):
        out.update(state='CONFLICT', source=None)
    elif state == 'PENDING':
        out.update(state=results.pop(), source='callback')
    return out
