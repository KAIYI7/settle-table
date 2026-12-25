"""Optional experimental checkout demo (synthetic); disabled without explicit config.

An organizer may ask an operator-run experimental checkout bridge to create one
synthetic, nonpayable checkout for a current suggested transfer whose receiver is
the organizer. SettleTable then only observes the bridge's outcome. This module
never writes a contribution, pending report or transfer and never changes accepted
command or result bytes, so settlement is unchanged by every outcome.

It is separate from ``payment_simulation``: its own configuration, namespace,
client, wire slot and suspension state. Only an opaque reference, an integer amount
and the literal currency are sent. It never provisions credentials or enables a
deployment.

Observed-evidence mode (``SETTLETABLE_CHECKOUT_DEMO_OBSERVED_EVIDENCE=true``) is a
separate opt-in for a bridge that observes the organizer's own wallet notification.
It stays display only. Every branch it adds is guarded by ``config.observed``; when
the variable is absent the behaviour is exactly the synthetic demo's.

Multi-diner observed mode (``SETTLETABLE_CHECKOUT_DEMO_OBSERVED_MULTI=true``, which
requires the observed flag) gives each diner who owes the organizer one single-use
observed checkout, at the diner's share minus a sen offset of 0 to 9 that keeps every
held amount in the meal distinct. Every branch it adds is guarded by ``config.multi``;
when the variable is absent the behaviour is exactly the single observed mode's.

Payback mode (``SETTLETABLE_CHECKOUT_DEMO_PAYBACK=true``, which requires multi mode) lets a
diner start the checkout for their own debt, so that the exact amount exists before they pay.
It still never writes a contribution, report or transfer. Every branch it adds is guarded by
``config.payback``; when the variable is absent the behaviour is exactly multi mode's.
"""
from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import http.client
import ipaddress
import json
import os
import re
import socket
import sqlite3
import ssl
import threading
import time
from urllib.parse import urlsplit
import uuid

from .authority import AuthorityError, _id, _require, _verifier, _wire
from .funding import PayerContributionRecord, compute_net_balances
from .settlement import PeerTransferRecord, compute_settlement

PURPOSE = 'checkout-demo-v1'
PREFIX = 'SETTLETABLE_CHECKOUT_DEMO_'
CONFIG_ERROR = 'invalid_checkout_demo_configuration'
BASIS_ERROR = 'invalid_finalization_basis'
RESPONSE_LIMIT = 8192
MAX_ATTEMPTS = 50
CHECKOUT_PATH = '/api/integrations/checkouts/'
CHECKOUT_FIELDS = frozenset({'reference', 'checkoutId', 'amountMinor', 'status', 'evidence',
                             'createdAt', 'expiresAt', 'reviewExpiresAt', 'revision'})
# Stored local states. OBSERVED carries a bridge status that maps to a display state.
STORED_STATES = frozenset({'REQUEST_UNKNOWN', 'NOT_CREATED', 'OBSERVED', 'REFERENCE_LOST',
                           'CONFLICT', 'UNEXPECTED_STATUS'})
# Latched states stop automatic actions and all further wire I/O for that intent.
LATCHED = frozenset({'CONFLICT', 'UNEXPECTED_STATUS'})
# Terminal under the eligibility rule: a new attempt may follow.
TERMINAL = frozenset({'NOT_CREATED', 'CONFLICT', 'EXPIRED', 'MANUALLY_CONFIRMED'})
FINAL_BRIDGE = frozenset({'MANUALLY_CONFIRMED', 'EXPIRED', 'REVIEW_EXPIRED'})
# Observed-evidence mode only.
OBSERVED_FLAG = PREFIX + 'OBSERVED_EVIDENCE'
EVIDENCE_MODE = 'OBSERVED_NOTIFICATION'
OBSERVED_FIELDS = CHECKOUT_FIELDS | {'evidenceMode'}
# Bridge refusals that create nothing; latched as CONFLICT with this reason.
OBSERVED_REFUSALS = frozenset({'OBSERVED_CHECKOUT_SPENT', 'OBSERVED_AMOUNT_MISMATCH'})
# A success body without the observed marker: latched as UNEXPECTED_STATUS with this reason.
MODE_MISMATCH = 'EVIDENCE_MODE_MISMATCH'
# Multi-diner observed mode only.
MULTI_FLAG = PREFIX + 'OBSERVED_MULTI'
MAX_OFFSET_SEN = 9
# Payback mode only: the diner may start the checkout for their own debt.
PAYBACK_FLAG = PREFIX + 'PAYBACK'
# One attempt per diner bounds the rows; this is only a technical sanity bound, not a policy.
MULTI_MAX_ATTEMPTS = 1_000_000
# A manually confirmed checkout holds its amount until its own payment window ends on the
# bridge clock. SettleTable compares with its own clock, so it keeps the amount this much
# longer to absorb clock skew between the two hosts.
HOLD_SKEW_MARGIN_SECONDS = 120
# A multi-mode status read starts no further bridge GET after this many seconds, so the
# process-wide wire slot is never held for long however many diners have open checkouts.
STATUS_READ_BUDGET_SECONDS = 10
# One WSGI worker: keep a status read from racing a PUT inside this process and
# leave request threads free for ordinary meal work. Not shared with I06.
_wire_slot = threading.Lock()

_COLUMNS = ('attempt', 'finalize_actor_id', 'finalize_command_id', 'sender_id', 'receiver_id',
            'amount_sen', 'reference', 'state', 'not_created_reason', 'dispatch_count',
            'checkout_id', 'bridge_status', 'evidence', 'revision', 'bridge_created_at',
            'expires_at', 'review_expires_at', 'observed_at')


def canonical_uuid(value):
    if type(value) is not str or len(value) != 36 or str(uuid.UUID(value)) != value:
        raise ValueError('invalid_uuid')
    return value


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate_field')
        result[key] = value
    return result


def _strict_json(raw):
    return json.loads(raw, object_pairs_hook=_pairs,
                      parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))


@dataclass(frozen=True)
class CheckoutDemoConfig:
    namespace: str
    base_url: str
    credential: str = field(repr=False)
    ca_file: str | None = None
    observed: bool = False
    multi: bool = False
    payback: bool = False

    def __post_init__(self):
        try:
            canonical_uuid(self.namespace)
            if type(self.observed) is not bool or type(self.multi) is not bool or (self.multi and not self.observed):
                raise ValueError()
            if type(self.payback) is not bool or (self.payback and not self.multi):
                raise ValueError()
            if type(self.credential) is not str or not re.fullmatch(r'[A-Za-z0-9_-]{32,256}', self.credential):
                raise ValueError()
            if type(self.base_url) is not str or not re.fullmatch(r'[!-~]{1,512}', self.base_url):
                raise ValueError()
            url = urlsplit(self.base_url)
            if (url.scheme not in ('http', 'https') or not url.hostname
                    or url.username is not None or url.password is not None
                    or url.path not in ('', '/') or '?' in self.base_url or '#' in self.base_url):
                raise ValueError()
            port = url.port if url.port is not None else (443 if url.scheme == 'https' else 80)
            if not 1 <= port <= 65535:
                raise ValueError()
            if url.scheme == 'http' and url.hostname != 'localhost' and not ipaddress.ip_address(url.hostname).is_loopback:
                raise ValueError()
            if self.ca_file is not None and (url.scheme != 'https' or type(self.ca_file) is not str
                                             or not self.ca_file):
                raise ValueError()
        except (ValueError, TypeError):
            raise ValueError(CONFIG_ERROR) from None

    @classmethod
    def from_env(cls, environ=None):
        env = os.environ if environ is None else environ
        # Exactly "true" opts in; any other present value, or the flag without the demo, fails startup.
        observed = env.get(OBSERVED_FLAG)
        if observed is not None and observed != 'true':
            raise ValueError(CONFIG_ERROR)
        # Multi-diner mode: exactly "true", and only together with the observed flag.
        multi = env.get(MULTI_FLAG)
        if multi is not None and (multi != 'true' or observed is None):
            raise ValueError(CONFIG_ERROR)
        # Payback mode: exactly "true", and only together with multi-diner mode.
        payback = env.get(PAYBACK_FLAG)
        if payback is not None and (payback != 'true' or multi is None):
            raise ValueError(CONFIG_ERROR)
        enabled = env.get(PREFIX + 'ENABLED', '0')
        if enabled == '0':
            if observed is not None:
                raise ValueError(CONFIG_ERROR)
            return None
        if enabled != '1':
            raise ValueError(CONFIG_ERROR)
        try:
            namespace = env[PREFIX + 'NAMESPACE']
            base_url = env[PREFIX + 'BASE_URL']
            has_direct = PREFIX + 'CREDENTIAL' in env
            secret_file = env.get(PREFIX + 'CREDENTIALS_FILE')
            if has_direct == (secret_file is not None):
                raise ValueError()
            if has_direct:
                credential = env[PREFIX + 'CREDENTIAL']
            else:
                # Container mode: a read-only mounted JSON file {"credential": "..."}.
                with open(secret_file, 'rb') as stream:
                    raw = stream.read(4097)
                if len(raw) > 4096:
                    raise ValueError()
                loaded = _strict_json(raw)
                if type(loaded) is not dict or set(loaded) != {'credential'}:
                    raise ValueError()
                credential = loaded['credential']
            ca_file = env.get(PREFIX + 'CA_FILE')
            if ca_file is not None and not ca_file:
                raise ValueError()
            # Its own namespace: never share the I06 installation namespace.
            if str(env.get('SETTLETABLE_KAIPAY_NAMESPACE', '')).lower() == str(namespace).lower():
                raise ValueError()
            if multi is not None:
                return cls(namespace, base_url, credential, ca_file, observed=True, multi=True,
                           payback=payback is not None)
            if observed is not None:
                return cls(namespace, base_url, credential, ca_file, observed=True)
            return cls(namespace, base_url, credential, ca_file)
        except (KeyError, ValueError, TypeError, OSError, RecursionError):
            raise ValueError(CONFIG_ERROR) from None


def checkout_reference(namespace, meal_id, finalize_actor_id, finalize_command_id, sender_id, receiver_id, attempt,
                       limit=MAX_ATTEMPTS):
    """UUIDv5 over the frozen basis. The amount and any offset never enter the reference."""
    _require(type(attempt) is int and 1 <= attempt <= limit, 'invalid_input')
    name = json.dumps([PURPOSE, meal_id, finalize_actor_id, finalize_command_id, sender_id, receiver_id, attempt],
                      ensure_ascii=True, separators=(',', ':'))
    return str(uuid.uuid5(uuid.UUID(namespace), name))


def display_status(status, evidence, observed=False):
    """Evidence-checked mapping. The evidence check takes precedence on every row."""
    if observed:
        return _observed_display_status(status, evidence)
    if evidence not in ('NONE', 'SYNTHETIC'):
        return 'UNEXPECTED_STATUS'
    if status == 'AWAITING_PAYMENT' and evidence == 'NONE':
        return 'AWAITING_EVIDENCE'
    if status in ('PAYMENT_DETECTED', 'AWAITING_VERIFICATION') and evidence == 'SYNTHETIC':
        return 'EVIDENCE_DETECTED'
    if status == 'AMBIGUOUS':
        return 'NEEDS_REVIEW'
    if status == 'MANUALLY_CONFIRMED' and evidence == 'SYNTHETIC':
        return 'MANUALLY_CONFIRMED'
    if status in ('EXPIRED', 'REVIEW_EXPIRED'):
        return 'EXPIRED'
    return 'UNEXPECTED_STATUS'


def _observed_display_status(status, evidence):
    """Observed-mode mapping (design D2). Evidence first: SYNTHETIC or anything unknown is unexpected."""
    if evidence not in ('NONE', 'NOTIFICATION_UNVERIFIED'):
        return 'UNEXPECTED_STATUS'
    if status == 'AWAITING_PAYMENT' and evidence == 'NONE':
        return 'AWAITING_EVIDENCE'
    if status in ('PAYMENT_DETECTED', 'AWAITING_VERIFICATION') and evidence == 'NOTIFICATION_UNVERIFIED':
        return 'EVIDENCE_DETECTED'
    if status == 'MANUALLY_CONFIRMED' and evidence == 'NOTIFICATION_UNVERIFIED':
        return 'MANUALLY_CONFIRMED'
    if status == 'AMBIGUOUS':
        return 'NEEDS_REVIEW'
    if status in ('EXPIRED', 'REVIEW_EXPIRED'):
        return 'EXPIRED'
    return 'UNEXPECTED_STATUS'


def _timestamp(value, nullable=False):
    if value is None and nullable:
        return
    if (type(value) is not str or not 20 <= len(value) <= 40
            or not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:.]+(Z|[+-][0-9]{2}:[0-9]{2})', value)
            or datetime.fromisoformat(value).tzinfo is None):
        raise ValueError('invalid_checkout_response')


def validate_checkout(data, observed=False):
    """The bridge GET/PUT body is an exact allowlist.

    In observed mode the body may also carry ``evidenceMode``. Its value is not
    judged here: a missing or different marker is a latched mode mismatch, decided
    when the observation is stored, never a transient failure.
    """
    if type(data) is not dict or (set(data) != CHECKOUT_FIELDS
                                  and not (observed and set(data) == OBSERVED_FIELDS)):
        raise ValueError('invalid_checkout_response')
    canonical_uuid(data['reference'])
    canonical_uuid(data['checkoutId'])
    if (type(data['amountMinor']) is not int or not 1 <= data['amountMinor'] <= 1_000_000_000
            or type(data['revision']) is not int or not 0 <= data['revision'] <= 9_223_372_036_854_775_807):
        raise ValueError('invalid_checkout_response')
    for key in ('status', 'evidence'):
        if type(data[key]) is not str or not re.fullmatch(r'[A-Z][A-Z_]{0,39}', data[key]):
            raise ValueError('invalid_checkout_response')
    _timestamp(data['createdAt'])
    _timestamp(data['expiresAt'])
    _timestamp(data['reviewExpiresAt'], nullable=True)
    return data


class CheckoutDemoClient:
    """Direct HTTP(S) to the pinned bridge; no environment proxies, redirects or cookies."""
    def __init__(self, config):
        self.config = config
        self.url = urlsplit(config.base_url)
        self.port = self.url.port if self.url.port is not None else (443 if self.url.scheme == 'https' else 80)
        try:
            self.addresses = tuple(dict.fromkeys(info[4][0] for info in socket.getaddrinfo(
                self.url.hostname, self.port, type=socket.SOCK_STREAM)))
            if not self.addresses or (self.url.scheme == 'http' and
                                     not all(ipaddress.ip_address(a).is_loopback for a in self.addresses)):
                raise ValueError()
            # A client-only trust anchor. SSL_CERT_FILE is never consulted or set.
            self.context = (ssl.create_default_context(cafile=config.ca_file)
                            if self.url.scheme == 'https' else None)
        except (OSError, ValueError, ssl.SSLError):
            raise ValueError(CONFIG_ERROR) from None
        self.admission_lock = threading.Lock()
        self.retry_not_before = 0
        self.suspended = False

    def _transport(self, method, retry=None):
        return {'transport': 'REQUEST_UNKNOWN' if method == 'PUT' else 'UNAVAILABLE', 'retry_after': retry}

    def admission(self):
        """The refusal a request would get right now without any I/O, or None."""
        with self.admission_lock:
            if self.suspended:
                return {'transport': 'UNAVAILABLE', 'retry_after': None}
            if time.monotonic() < self.retry_not_before:
                return {'transport': 'UNAVAILABLE',
                        'retry_after': max(1, int(self.retry_not_before - time.monotonic()) + 1)}
        return None

    def _connect(self, deadline):
        """Try each pinned address in order inside the whole-request deadline."""
        for address in self.addresses:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                return socket.create_connection((address, self.port), timeout=min(2, remaining))
            except OSError:
                continue
        raise TimeoutError()

    def request(self, method, reference, amount):
        """At most one request. Returns {'checkout'}, {'error'} or {'transport'}."""
        if method not in ('GET', 'PUT'):
            raise ValueError('invalid_method')
        canonical_uuid(reference)
        refused = self.admission()
        if refused is not None:
            return refused
        connection = None
        timer = None
        sock = None
        sockets = []

        def abort():
            for active in sockets:
                try:
                    active.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
        try:
            deadline = time.monotonic() + 5
            sock = self._connect(deadline)
            sockets.append(sock)
            timer = threading.Timer(max(0.001, deadline - time.monotonic()), abort)
            timer.daemon = True
            timer.start()
            if self.context:
                sock.settimeout(max(0.001, deadline - time.monotonic()))
                sock = self.context.wrap_socket(sock, server_hostname=self.url.hostname,
                                                do_handshake_on_connect=False)
                sockets.append(sock)
                sock.do_handshake()
            connection = http.client.HTTPConnection(self.url.hostname, self.port, timeout=2)
            connection.sock = sock
            sock.settimeout(max(0.001, deadline - time.monotonic()))
            body = (json.dumps({'amountMinor': amount, 'currency': 'MYR'}, separators=(',', ':'))
                    if method == 'PUT' else None)
            headers = {'Authorization': 'Bearer ' + self.config.credential,
                       'Accept': 'application/json', 'Connection': 'close'}
            if body is not None:
                headers['Content-Type'] = 'application/json'
            connection.request(method, CHECKOUT_PATH + reference, body=body, headers=headers)
            sock.settimeout(max(0.001, deadline - time.monotonic()))
            response = connection.getresponse()
            raw = bytearray()
            while not response.isclosed():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError()
                sock.settimeout(remaining)
                chunk = response.read1(min(1024, RESPONSE_LIMIT + 1 - len(raw)))
                if not chunk:
                    break
                raw.extend(chunk)
                if len(raw) > RESPONSE_LIMIT:
                    raise ValueError('invalid_checkout_response')
            if response.length not in (None, 0):
                raise ValueError('invalid_checkout_response')
            status = response.status
            json_body = response.getheader('Content-Type', '').split(';')[0].strip().lower() == 'application/json'
            if status in (200, 201) and json_body and (status == 200 or method == 'PUT'):
                return {'checkout': validate_checkout(_strict_json(raw), self.config.observed)}
            if json_body and status in (404, 409):
                payload = _strict_json(raw)
                code = payload.get('error') if type(payload) is dict and set(payload) == {'error'} else None
                if status == 404 and method == 'GET' and code == 'REFERENCE_NOT_FOUND':
                    return {'error': code}
                if status == 409 and method == 'PUT' and code in ('SAME_AMOUNT_HELD', 'REFERENCE_CONFLICT'):
                    return {'error': code}
                if status == 409 and method == 'PUT' and self.config.observed and code in OBSERVED_REFUSALS:
                    return {'error': code}
            retry = response.getheader('Retry-After', '')
            retry = max(1, min(120, int(retry))) if re.fullmatch(r'[0-9]{1,3}', retry) else None
            with self.admission_lock:
                if status in (400, 401, 403):
                    # Operator correction and a process restart are required.
                    self.suspended = True
                if status == 429:
                    retry = retry or 1
                    self.retry_not_before = max(self.retry_not_before, time.monotonic() + retry)
            if status in (400, 401, 403, 429):
                return {'transport': 'UNAVAILABLE', 'retry_after': retry}
            return self._transport(method, retry)
        except (OSError, ValueError, http.client.HTTPException, RecursionError):
            return self._transport(method)
        finally:
            if timer:
                timer.cancel()
            if connection:
                connection.close()
            if sock is not None:
                sock.close()


# --- Authority-side state (caller-owned short SQLite transactions) ---

def _finalize_basis(authority, meal_id, state):
    """The unique accepted Finalize actor and command, checked byte for byte."""
    found = []
    for actor, command_id, body, digest, result in authority._db.execute(
            'SELECT participant_id,command_id,body,digest,result FROM commands WHERE meal_id=? AND security=0',
            (meal_id,)):
        command = json.loads(body)
        accepted = json.loads(result)
        if command.get('kind') == 'Finalize' or accepted.get('kind') == 'Finalize':
            _require(command.get('kind') == accepted.get('kind') == 'Finalize', BASIS_ERROR)
            _require(_wire(command) == body and _wire(accepted) == result
                     and digest == hashlib.sha256(b'settletable-command-digest-v1\0' + body).digest(), BASIS_ERROR)
            _id(actor)
            _id(command_id)
            _require(command.get('command_id') == accepted.get('command_id') == command_id, BASIS_ERROR)
            # The same consistency checks as Authority._finalized_allocation.
            revision, financial_revision = accepted.get('revision'), accepted.get('financial_revision')
            _require(type(revision) is int and 1 <= revision <= state['revision']
                     and type(financial_revision) is int and financial_revision == state['financial_revision']
                     and command.get('expected_revision') == revision - 1
                     and command.get('expected_financial_revision') == financial_revision
                     and accepted.get('calculation') == state['calculation'], BASIS_ERROR)
            found.append((actor, command_id))
    _require(len(found) == 1, BASIS_ERROR)
    return found[0]


def current_settlement(authority, meal_id, state):
    """Recompute the settlement exactly as the meal snapshot does (read only)."""
    db = authority._db
    people = db.execute('SELECT id,name,organizer,active FROM participants WHERE meal_id=?', (meal_id,)).fetchall()
    names = {p[0]: p[1] for p in people}
    contributions = tuple(
        PayerContributionRecord(
            contribution_id=r[0], command_id=r[1], participant_id=r[2], participant_name=names.get(r[2], r[2]),
            amount_sen=r[3], payment_method=r[4], created_at=r[5], created_by=r[6], status=r[7],
            reversed_at=r[8], reversed_by=r[9], reversal_command_id=r[10], reversal_reason=r[11])
        for r in db.execute('''SELECT contribution_id,command_id,participant_id,amount_sen,payment_method,
            created_at,created_by,status,reversed_at,reversed_by,reversal_command_id,reversal_reason
            FROM payer_contributions WHERE meal_id=? ORDER BY created_at ASC, contribution_id ASC''', (meal_id,)))
    funding, net_balances = compute_net_balances(
        consumption_records=[(p['participant_id'], p['sen']) for p in state['calculation']['consumption']],
        participant_names=names, active_participants={p[0] for p in people if p[3]},
        active_contributions=contributions, receipt_total_sen=state['receipt']['total_sen'])
    transfers = tuple(
        PeerTransferRecord(
            transfer_id=r[0], command_id=r[1], sender_id=r[2], receiver_id=r[3], amount_sen=r[4], note=r[5],
            created_at=r[6], created_by=r[7], status=r[8], reversed_at=r[9], reversed_by=r[10],
            reversal_command_id=r[11], reversal_reason=r[12], written_off_sen=r[13])
        for r in db.execute('''SELECT transfer_id,command_id,sender_id,receiver_id,amount_sen,note,created_at,
            created_by,status,reversed_at,reversed_by,reversal_command_id,reversal_reason,written_off_sen
            FROM peer_transfers WHERE meal_id=? ORDER BY created_at ASC, transfer_id ASC''', (meal_id,)))
    return compute_settlement(base_net_balances=net_balances, transfers=transfers,
                              unfunded_sen=funding.unfunded_sen)


def _suggestions(settlement):
    return tuple((s.sender_id, s.receiver_id, s.amount_sen) for s in settlement.suggested_transfers)


def current_suggestions(authority, meal_id, state):
    return _suggestions(current_settlement(authority, meal_id, state))


def _display(row, observed=False):
    if row['state'] == 'OBSERVED':
        return display_status(row['bridge_status'], row['evidence'], observed)
    if row['state'] == 'REFERENCE_LOST':
        return 'UNAVAILABLE'
    return row['state']


def _target(row):
    return (row['sender_id'], row['receiver_id'], row['amount_sen'])


def _context(authority, credential, meal_id, config, own=False):
    """Authorize the organizer and validate every frozen intent against its basis.

    ``own`` (payback mode) authorizes a diner for their own debt instead. ``actor`` is always the
    receiver, the organizer; ``caller`` is the person whose session this is.
    """
    _id(meal_id)
    caller, organizer = authority._authenticate(_verifier(credential), meal_id)
    if own:
        _require(config.payback and not organizer, 'forbidden')
        organizers = authority._db.execute(
            'SELECT id FROM participants WHERE meal_id=? AND organizer=1 AND active=1', (meal_id,)).fetchall()
        _require(len(organizers) == 1, 'exact_amount_not_available')
        actor = organizers[0][0]
    else:
        _require(bool(organizer), 'forbidden')
        actor = caller
    state = json.loads(authority._db.execute('SELECT state FROM meals WHERE id=?', (meal_id,)).fetchone()[0])
    _require(state['calculation'] is not None, 'meal_not_finalized')
    final_actor, final_command = _finalize_basis(authority, meal_id, state)
    settlement = current_settlement(authority, meal_id, state)
    suggestions = _suggestions(settlement)
    offsets = dict(authority._db.execute(
        'SELECT attempt,offset_sen FROM checkout_demo_offsets WHERE meal_id=?', (meal_id,)).fetchall())
    limit = MULTI_MAX_ATTEMPTS if config.multi else MAX_ATTEMPTS
    rows = []
    for values in authority._db.execute(
            f'SELECT {",".join(_COLUMNS)} FROM checkout_demos WHERE meal_id=? ORDER BY attempt', (meal_id,)):
        row = dict(zip(_COLUMNS, values))
        _require(row['attempt'] == len(rows) + 1 and row['attempt'] <= limit and row['state'] in STORED_STATES
                 and (row['finalize_actor_id'], row['finalize_command_id']) == (final_actor, final_command)
                 and row['reference'] == checkout_reference(config.namespace, meal_id, final_actor, final_command,
                                                            row['sender_id'], row['receiver_id'], row['attempt'],
                                                            limit)
                 and (row['state'] != 'OBSERVED' or row['checkout_id'] is not None),
                 'checkout_demo_conflict')
        if config.multi:
            # Every multi-diner intent froze its offset with it; one intent per diner.
            offset = offsets.get(row['attempt'])
            _require(type(offset) is int and 0 <= offset <= MAX_OFFSET_SEN and offset < row['amount_sen']
                     and all(r['sender_id'] != row['sender_id'] for r in rows), 'checkout_demo_conflict')
            row['offset_sen'] = offset
            row['pay_sen'] = row['amount_sen'] - offset
        else:
            row['pay_sen'] = row['amount_sen']
        rows.append(row)
    # An offset row without its intent, or any offset row outside multi mode, fails closed.
    _require(set(offsets) <= {r['attempt'] for r in rows} and (config.multi or not offsets), 'checkout_demo_conflict')
    ctx = {'meal_id': meal_id, 'actor': actor, 'caller': caller, 'finalize': (final_actor, final_command),
           'suggestions': suggestions, 'rows': rows, 'observed': config.observed}
    if config.multi:
        ctx.update(multi=True, now=authority._now())
    if config.payback:
        creditors = {b.participant_id for b in settlement.outstanding_net_balances if b.outstanding_net_balance_sen > 0}
        ctx.update(
            payback=True,
            # Only then does one confirmed payment leave every other diner's debt as it is.
            only_organizer_owed=settlement.unfunded_blocker_sen == 0 and creditors == {actor},
            reporting={r[0] for r in authority._db.execute(
                "SELECT sender_id FROM pending_transfers WHERE meal_id=? AND receiver_id=? AND status='pending'",
                (meal_id, actor))},
            counted=set(authority._db.execute(
                "SELECT sender_id,amount_sen FROM peer_transfers WHERE meal_id=? AND receiver_id=? AND status='confirmed'",
                (meal_id, actor))))
    return ctx


def _decide(ctx, sender_id, amount_sen):
    """The single eligibility rule for both the eligible list and an explicit request."""
    observed = ctx['observed']
    target = (sender_id, ctx['actor'], amount_sen)
    _require(target in ctx['suggestions'], 'checkout_demo_stale')
    # No repeated "confirmed" demos for the same unchanged debt.
    _require(not any(_display(r, observed) == 'MANUALLY_CONFIRMED' and _target(r) == target for r in ctx['rows']),
             'checkout_demo_already_confirmed')
    latest = ctx['rows'][-1] if ctx['rows'] else None
    if latest is None:
        return 'NEW', None
    shown = _display(latest, observed)
    if shown not in TERMINAL:
        _require(_target(latest) == target and latest['state'] == 'REQUEST_UNKNOWN', 'checkout_demo_active')
        return 'CHECK', latest
    if observed:
        # One attempt per meal. The only further PUT is the identical same-reference re-PUT
        # after a checked absence, and only while no checkout was ever bound.
        _require(shown == 'NOT_CREATED' and latest['not_created_reason'] == 'REFERENCE_NOT_FOUND'
                 and latest['checkout_id'] is None and _target(latest) == target, 'resource_limit')
        return 'RETRY', latest
    if shown == 'NOT_CREATED' and _target(latest) == target:
        return 'RETRY', latest
    _require(latest['attempt'] < MAX_ATTEMPTS, 'resource_limit')
    return 'NEW', latest


def _epoch(value):
    return datetime.fromisoformat(value).timestamp()


def holds_amount(row, now):
    """Multi mode: whether this intent may still hold its amount on the bridge (exclusion set a).

    A superset of the bridge's own rule, from what SettleTable last stored: anything that
    may exist on the bridge and is not known to have ended holds its amount. A confirmed
    checkout holds until its payment window ends, plus a clock-skew margin. Ended checkouts
    and refusals that created nothing never hold. A checked absence keeps its amount for
    the identical re-PUT that may follow.
    """
    state = row['state']
    if state == 'NOT_CREATED':
        return row['not_created_reason'] == 'REFERENCE_NOT_FOUND'
    if state == 'CONFLICT' and row['checkout_id'] is None and row['not_created_reason'] in OBSERVED_REFUSALS:
        return False
    if state != 'OBSERVED':
        return True  # REQUEST_UNKNOWN, REFERENCE_LOST, other CONFLICT and UNEXPECTED_STATUS.
    if row['bridge_status'] in ('EXPIRED', 'REVIEW_EXPIRED'):
        return False
    if row['bridge_status'] == 'MANUALLY_CONFIRMED':
        return now < _epoch(row['expires_at']) + HOLD_SKEW_MARGIN_SECONDS
    return True


def excluded_amounts(ctx, sender_id):
    """Multi mode: (a) every amount still held in this meal, and (b) the unadjusted share of
    every other diner who owes the organizer and has no confirmed checkout.

    Payback mode excludes more: every amount this meal ever gave out, because an expired one may
    still be paid late, and the share of a diner confirmed only on the bridge, who still owes.
    It also excludes what this diner already has confirmed: the same number again would look counted.
    """
    if ctx.get('payback'):
        return ({r['pay_sen'] for r in ctx['rows']}
                | {amount for sender, amount in ctx['counted'] if sender == sender_id}
                | {amount for sender, receiver, amount in ctx['suggestions']
                   if receiver == ctx['actor'] and sender != sender_id})
    held = {r['pay_sen'] for r in ctx['rows'] if holds_amount(r, ctx['now'])}
    confirmed = {r['sender_id'] for r in ctx['rows'] if _display(r, True) == 'MANUALLY_CONFIRMED'}
    owed = {amount for sender, receiver, amount in ctx['suggestions']
            if receiver == ctx['actor'] and sender != sender_id and sender not in confirmed}
    return held | owed


def allocate_offset(share_sen, excluded):
    """The smallest k in 0..9 with share - k not excluded and at least 1 sen, or None.

    Subtract only: nobody pays more than their share, and the organizer absorbs at most 9 sen.
    """
    for offset in range(MAX_OFFSET_SEN + 1):
        amount = share_sen - offset
        if amount < 1:
            return None
        if amount not in excluded:
            return offset
    return None


def _decide_multi(ctx, sender_id, share_sen, pay_sen=None):
    """Multi mode: one single-use intent per diner who owes the organizer.

    Returns (action, row, offset). ``pay_sen``, when given, is the organizer's consent to the
    exact amount shown; any other allocation is refused rather than silently substituted.
    """
    if ctx.get('payback'):
        return _decide_payback(ctx, sender_id, share_sen, pay_sen)
    target = (sender_id, ctx['actor'], share_sen)
    _require(target in ctx['suggestions'], 'checkout_demo_stale')
    mine = [r for r in ctx['rows'] if r['sender_id'] == sender_id]
    _require(not any(_display(r, True) == 'MANUALLY_CONFIRMED' and _target(r) == target for r in mine),
             'checkout_demo_already_confirmed')
    if mine:
        row, = mine
        shown = _display(row, True)
        if shown not in TERMINAL:
            _require(_target(row) == target and row['state'] == 'REQUEST_UNKNOWN', 'checkout_demo_active')
            return 'CHECK', row, row['offset_sen']
        # Single use: the only further PUT is the identical same-reference re-PUT after a
        # checked absence, and only while no checkout was ever bound.
        _require(shown == 'NOT_CREATED' and row['not_created_reason'] == 'REFERENCE_NOT_FOUND'
                 and row['checkout_id'] is None and _target(row) == target, 'resource_limit')
        _require(pay_sen is None or pay_sen == row['pay_sen'], 'checkout_demo_amount_changed')
        return 'RETRY', row, row['offset_sen']
    offset = allocate_offset(share_sen, excluded_amounts(ctx, sender_id))
    _require(offset is not None, 'checkout_demo_no_free_amount')
    _require(pay_sen is None or pay_sen == share_sen - offset, 'checkout_demo_amount_changed')
    return 'NEW', None, offset


def _decide_payback(ctx, sender_id, share_sen, pay_sen=None):
    """Payback mode: one rule for the organizer's offers, the organizer's request and the diner's start."""
    row = next((r for r in ctx['rows'] if r['sender_id'] == sender_id), None)
    if row is not None and row['state'] == 'REQUEST_UNKNOWN':
        return 'CHECK', row, row['offset_sen']  # Only reads, so nothing about the bill matters.
    target = (sender_id, ctx['actor'], share_sen)
    _require(target in ctx['suggestions'], 'checkout_demo_stale')
    _require(ctx['only_organizer_owed'] and sender_id not in ctx['reporting'], 'exact_amount_not_available')
    if row is not None:
        # Single use, as in multi mode: only the identical re-PUT after a checked absence.
        _require(row['state'] == 'NOT_CREATED' and row['not_created_reason'] == 'REFERENCE_NOT_FOUND'
                 and row['checkout_id'] is None and _target(row) == target
                 # Counted since the first try: the same amount again would look confirmed already.
                 and (sender_id, row['pay_sen']) not in ctx['counted'], 'exact_amount_not_available')
        offset = row['offset_sen']
    else:
        offset = allocate_offset(share_sen, excluded_amounts(ctx, sender_id))
        _require(offset is not None, 'checkout_demo_no_free_amount')
    _require(pay_sen is None or pay_sen == share_sen - offset, 'checkout_demo_amount_changed')
    return ('NEW' if row is None else 'RETRY'), row, offset


def _skipped(ctx, row):
    """Payback mode: nothing more to learn about this checkout, so the bridge is not asked again.

    Its exact amount is already counted from this diner, or they owe the organizer nothing now.
    """
    return bool(ctx.get('payback')) and (
        (row['sender_id'], row['pay_sen']) in ctx['counted']
        or not any(sender == row['sender_id'] and receiver == ctx['actor'] for sender, receiver, _ in ctx['suggestions']))


def _eligible(ctx):
    out = []
    for sender, receiver, amount in ctx['suggestions']:
        if receiver != ctx['actor']:
            continue
        try:
            action, _ = _decide(ctx, sender, amount)
        except AuthorityError:
            continue
        if action != 'CHECK':
            out.append({'senderId': sender, 'receiverId': receiver, 'amountSen': amount, 'action': action})
    return out


def _eligible_multi(ctx):
    """Multi mode: the offers (share, offset, exact amount) and the diners with no free amount."""
    offers, waiting = [], []
    for sender, receiver, amount in ctx['suggestions']:
        if receiver != ctx['actor']:
            continue
        try:
            action, _, offset = _decide_multi(ctx, sender, amount)
        except AuthorityError as error:
            if error.code == 'checkout_demo_no_free_amount':
                waiting.append({'senderId': sender, 'receiverId': receiver, 'amountSen': amount})
            continue
        if action != 'CHECK':
            offers.append({'senderId': sender, 'receiverId': receiver, 'amountSen': amount, 'action': action,
                           'offsetSen': offset, 'paySen': amount - offset})
    return offers, waiting


def _intent(ctx, row, check):
    shown = _display(row, ctx['observed'])
    intent = {
        'attempt': row['attempt'], 'reference': row['reference'],
        'senderId': row['sender_id'], 'receiverId': row['receiver_id'], 'amountSen': row['amount_sen'],
        'state': 'UNAVAILABLE' if check == 'UNAVAILABLE' and shown not in LATCHED else shown,
        'lastKnownState': shown, 'notCreatedReason': row['not_created_reason'],
        'referenceLost': row['state'] == 'REFERENCE_LOST',
        'checkoutId': row['checkout_id'], 'bridgeStatus': row['bridge_status'],
        'evidence': row['evidence'], 'revision': row['revision'],
        'createdAt': row['bridge_created_at'], 'expiresAt': row['expires_at'],
        'reviewExpiresAt': row['review_expires_at'], 'observedAt': row['observed_at'],
        'possibleDispatches': row['dispatch_count'],
        'stale': _target(row) not in ctx['suggestions'],
        'terminal': shown in TERMINAL, 'latched': shown in LATCHED,
    }
    if ctx.get('multi'):
        intent.update(offsetSen=row['offset_sen'], paySen=row['pay_sen'])
    if ctx.get('payback'):
        intent['skipped'] = _skipped(ctx, row)
    return intent


def _projection(ctx, last_check=None, retry_after=None, checks=None):
    latest = ctx['rows'][-1] if ctx['rows'] else None
    if not ctx.get('multi'):
        intent = _intent(ctx, latest, last_check) if latest is not None else None
        result = {'enabled': True, 'synthetic': True, 'intent': intent, 'eligible': _eligible(ctx),
                  'lastCheck': last_check, 'retryAfter': retry_after}
        if ctx['observed']:
            result.update(synthetic=False, observed=True, evidenceMode=EVIDENCE_MODE)
        return result
    # Multi mode: every intent of the meal, each with the outcome of its own check this time.
    checks = checks or {}
    offers, waiting = _eligible_multi(ctx)
    return {'enabled': True, 'synthetic': False,
            'intent': _intent(ctx, latest, checks.get(latest['attempt'])) if latest is not None else None,
            'eligible': offers, 'lastCheck': last_check, 'retryAfter': retry_after,
            'observed': True, 'evidenceMode': EVIDENCE_MODE, 'multi': True,
            'intents': [_intent(ctx, row, checks.get(row['attempt'])) for row in ctx['rows']],
            'noFreeAmount': waiting}


def _transaction_failure(authority, error, attempted):
    uncertain = attempted and authority._db is not None and not authority._db.in_transaction
    authority._rollback()
    if uncertain:
        raise AuthorityError('commit_uncertain') from None
    if isinstance(error, AuthorityError):
        raise error
    if isinstance(error, sqlite3.Error):
        authority._storage_failure(error)
    if isinstance(error, RuntimeError):
        raise AuthorityError('storage_error') from None
    raise AuthorityError(BASIS_ERROR) from None


def _transaction(authority, write, work, stage):
    attempted = False
    try:
        _require(authority._db is not None, 'storage_error')
        authority._db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
        result = work()
        authority._hook(f'checkout_demo_before_{stage}_commit')
        attempted = True
        authority._db.execute('COMMIT')
        authority._hook(f'checkout_demo_after_{stage}_commit')
        return result
    except Exception as error:
        _transaction_failure(authority, error, attempted)


def _update(authority, ctx, row, **values):
    assignments = ','.join(f'{key}=?' for key in values)
    authority._db.execute(f'UPDATE checkout_demos SET {assignments} WHERE meal_id=? AND attempt=? AND reference=?',
                          (*values.values(), ctx['meal_id'], row['attempt'], row['reference']))
    row.update(values)


def _apply_observation(authority, ctx, row, method, observation):
    """Old responses cannot regress newer evidence; mismatches fail closed."""
    if row['state'] in LATCHED:
        return None
    now = authority._now()
    observed = ctx['observed']
    if 'checkout' in observation:
        data = observation['checkout']
        if observed and data.get('evidenceMode') != EVIDENCE_MODE:
            # A bridge in another mode answered: never bind it, and stop all further I/O.
            _update(authority, ctx, row, state='UNEXPECTED_STATUS', not_created_reason=MODE_MISMATCH,
                    observed_at=now)
            return 'OK'
        # The amount sent: the share, less the frozen offset in multi-diner mode.
        if data['reference'] != row['reference'] or data['amountMinor'] != row['pay_sen']:
            _update(authority, ctx, row, state='CONFLICT', observed_at=now)
            return 'OK'
        if row['checkout_id'] is not None:
            if data['checkoutId'] != row['checkout_id'] or data['createdAt'] != row['bridge_created_at']:
                _update(authority, ctx, row, state='CONFLICT', observed_at=now)
                return 'OK'
            if data['revision'] < row['revision']:
                return 'OK'
            if data['revision'] == row['revision'] and (
                    data['status'], data['evidence'], data['expiresAt'], data['reviewExpiresAt']) != (
                    row['bridge_status'], row['evidence'], row['expires_at'], row['review_expires_at']):
                _update(authority, ctx, row, state='CONFLICT', observed_at=now)
                return 'OK'
            terminal_change = (row['bridge_status'] in FINAL_BRIDGE and data['status'] != row['bridge_status'])
        else:
            terminal_change = False
        shown = display_status(data['status'], data['evidence'], observed)
        _update(authority, ctx, row,
                state='UNEXPECTED_STATUS' if shown == 'UNEXPECTED_STATUS' or terminal_change else 'OBSERVED',
                not_created_reason=None, checkout_id=data['checkoutId'], bridge_status=data['status'],
                evidence=data['evidence'], revision=data['revision'], bridge_created_at=data['createdAt'],
                expires_at=data['expiresAt'], review_expires_at=data['reviewExpiresAt'], observed_at=now)
        return 'OK'
    code = observation.get('error')
    if observed and code in OBSERVED_REFUSALS and method == 'PUT':
        # Nothing was created: a latched terminal refusal, never NOT_CREATED, so no RETRY follows.
        _update(authority, ctx, row, state='CONFLICT', observed_at=now,
                not_created_reason=code if row['checkout_id'] is None else None)
        return 'OK'
    if code == 'REFERENCE_CONFLICT' and method == 'PUT':
        _update(authority, ctx, row, state='CONFLICT', observed_at=now)
        return 'OK'
    if code == 'SAME_AMOUNT_HELD' and method == 'PUT':
        if row['checkout_id'] is None:
            _update(authority, ctx, row, state='NOT_CREATED', not_created_reason='SAME_AMOUNT_HELD', observed_at=now)
        else:
            _update(authority, ctx, row, state='CONFLICT', observed_at=now)
        return 'OK'
    if code == 'REFERENCE_NOT_FOUND' and method == 'GET':
        if row['checkout_id'] is not None:
            # Snapshot loss: shown as unavailable until the operator decides. Never recreated.
            _update(authority, ctx, row, state='REFERENCE_LOST', observed_at=now)
        elif row['state'] == 'REQUEST_UNKNOWN':
            # Checked absence: one explicit, identical re-PUT becomes possible.
            _update(authority, ctx, row, state='NOT_CREATED', not_created_reason='REFERENCE_NOT_FOUND',
                    observed_at=now)
        else:
            _update(authority, ctx, row, observed_at=now)
        return 'OK'
    _require(observation.get('transport') in ('REQUEST_UNKNOWN', 'UNAVAILABLE'), 'invalid_input')
    return observation['transport']


def _store(authority, credential, meal_id, config, attempt, reference, method, observation, checks=None):
    """Store one bridge answer. ``checks`` (multi mode) collects each intent's check outcome."""
    def work():
        ctx = _context(authority, credential, meal_id, config)
        row = next((r for r in ctx['rows'] if r['attempt'] == attempt), None)
        _require(row is not None and row['reference'] == reference, 'checkout_demo_conflict')
        check = _apply_observation(authority, ctx, row, method, observation)
        if checks is None:
            return _projection(ctx, check, observation.get('retry_after'))
        checks[attempt] = check
        return _projection(ctx, 'UNAVAILABLE' if 'UNAVAILABLE' in checks.values() else check,
                           observation.get('retry_after'), checks)
    return _transaction(authority, True, work, 'observation')


def _read(authority, credential, meal_id, config):
    return _transaction(authority, False, lambda: _context(authority, credential, meal_id, config), 'read')


def checkout_demo_status(authority, credential, meal_id, config, client):
    """Organizer status read: at most one bridge GET, never a PUT."""
    if not _wire_slot.acquire(blocking=False):
        return _projection(_read(authority, credential, meal_id, config), 'BUSY', 2)
    try:
        ctx = _read(authority, credential, meal_id, config)
        if config.multi:
            return _multi_status(authority, credential, meal_id, config, client, ctx)
        latest = ctx['rows'][-1] if ctx['rows'] else None
        if latest is None or latest['state'] in LATCHED:
            return _projection(ctx)
        _require(not authority._db.in_transaction, 'storage_error')
        observation = client.request('GET', latest['reference'], latest['amount_sen'])
        return _store(authority, credential, meal_id, config, latest['attempt'], latest['reference'],
                      'GET', observation)
    finally:
        _wire_slot.release()


def _multi_status(authority, credential, meal_id, config, client, ctx):
    """Multi mode: one bridge GET for each intent that is neither finished nor latched.

    There is no list route, so each open checkout is read by its own reference, one at a
    time under the wire slot, and each answer is stored in its own short transaction.
    The wire slot is bounded: after the first transport failure (the bridge is not answering)
    or once the read budget is spent, no further GET is started in this read, and the
    remaining intents are shown unavailable for this check with their stored state kept.
    """
    open_rows = [r for r in ctx['rows'] if r['state'] not in LATCHED and _display(r, True) not in TERMINAL
                 and not _skipped(ctx, r)]
    if not open_rows:
        return _projection(ctx)
    checks, result, retry = {}, None, None
    deadline = time.monotonic() + STATUS_READ_BUDGET_SECONDS
    for index, row in enumerate(open_rows):
        if index and ('UNAVAILABLE' in checks.values() or time.monotonic() >= deadline):
            for skipped in open_rows[index:]:
                checks[skipped['attempt']] = 'UNAVAILABLE'
            result = _projection(_read(authority, credential, meal_id, config), 'UNAVAILABLE', None, checks)
            break
        _require(not authority._db.in_transaction, 'storage_error')
        observation = client.request('GET', row['reference'], row['pay_sen'])
        if observation.get('retry_after') is not None:
            retry = max(retry or 0, observation['retry_after'])
        result = _store(authority, credential, meal_id, config, row['attempt'], row['reference'],
                        'GET', observation, checks)
    result['retryAfter'] = retry
    return result


def request_checkout_demo(authority, credential, meal_id, config, client, sender_id, amount_sen, pay_sen=None):
    """Explicit organizer action: freeze in BEGIN IMMEDIATE, then at most one PUT or GET.

    In multi-diner mode ``pay_sen`` is required: the exact amount the organizer was shown.
    """
    _require(config.multi == (pay_sen is not None), 'invalid_input')
    if not _wire_slot.acquire(blocking=False):
        return _projection(_read(authority, credential, meal_id, config), 'BUSY', 2)
    try:
        # A suspended or cooling-down client would send nothing: freeze nothing either.
        refused = client.admission()
        if refused is not None:
            ctx = _read(authority, credential, meal_id, config)
            # Still report stale/active/confirmed refusals.
            if config.multi:
                _decide_multi(ctx, sender_id, amount_sen, pay_sen)
                # Nothing was checked: every intent that is not latched is unavailable this time.
                checks = {r['attempt']: 'UNAVAILABLE' for r in ctx['rows']
                          if r['state'] not in LATCHED and _display(r, True) not in TERMINAL}
                return _projection(ctx, 'UNAVAILABLE', refused.get('retry_after'), checks)
            _decide(ctx, sender_id, amount_sen)
            return _projection(ctx, 'UNAVAILABLE', refused.get('retry_after'))

        def work():
            ctx = _context(authority, credential, meal_id, config)
            if config.multi:
                return _freeze_multi(authority, ctx, meal_id, config, sender_id, amount_sen, pay_sen)
            action, latest = _decide(ctx, sender_id, amount_sen)
            if action == 'CHECK':
                return 'GET', latest
            if action == 'RETRY':
                _update(authority, ctx, latest, state='REQUEST_UNKNOWN', not_created_reason=None,
                        dispatch_count=latest['dispatch_count'] + 1)
                return 'PUT', latest
            attempt = 1 if latest is None else latest['attempt'] + 1
            final_actor, final_command = ctx['finalize']
            reference = checkout_reference(config.namespace, meal_id, final_actor, final_command,
                                           sender_id, ctx['actor'], attempt)
            # The durable possible-dispatch marker is written before any byte is sent.
            authority._db.execute('''INSERT INTO checkout_demos
                (meal_id,attempt,finalize_actor_id,finalize_command_id,sender_id,receiver_id,amount_sen,
                 reference,initiated_by,created_at,state,dispatch_count) VALUES (?,?,?,?,?,?,?,?,?,?,?,1)''',
                (meal_id, attempt, final_actor, final_command, sender_id, ctx['actor'], amount_sen,
                 reference, ctx['actor'], authority._now(), 'REQUEST_UNKNOWN'))
            return 'PUT', {'attempt': attempt, 'reference': reference, 'pay_sen': amount_sen}
        method, row = _transaction(authority, True, work, 'intent')
        # Recheck current organizer access after releasing the write lock.
        _require(authority.authenticate(credential, meal_id)[1], 'forbidden')
        _require(not authority._db.in_transaction, 'storage_error')
        observation = client.request(method, row['reference'], row['pay_sen'])
        return _store(authority, credential, meal_id, config, row['attempt'], row['reference'], method, observation,
                      {} if config.multi else None)
    finally:
        _wire_slot.release()


def _freeze_multi(authority, ctx, meal_id, config, sender_id, share_sen, pay_sen):
    """Multi mode, inside the caller's BEGIN IMMEDIATE: decide, allocate and freeze one intent.

    The write lock serializes every allocation in the database, so two allocations for the
    same meal always see each other: the second excludes the first's amount.
    """
    action, row, offset = _decide_multi(ctx, sender_id, share_sen, pay_sen)
    if action == 'CHECK':
        return 'GET', row
    if action == 'RETRY':
        _update(authority, ctx, row, state='REQUEST_UNKNOWN', not_created_reason=None,
                dispatch_count=row['dispatch_count'] + 1)
        return 'PUT', row
    attempt = len(ctx['rows']) + 1
    pay = share_sen - offset
    # Defence in depth: the frozen amount is not held by any other intent of this meal.
    _require(not any(r['pay_sen'] == pay and (ctx.get('payback') or holds_amount(r, ctx['now'])) for r in ctx['rows']),
             'checkout_demo_conflict')
    final_actor, final_command = ctx['finalize']
    reference = checkout_reference(config.namespace, meal_id, final_actor, final_command,
                                   sender_id, ctx['actor'], attempt, MULTI_MAX_ATTEMPTS)
    # The durable possible-dispatch marker and the offset are written before any byte is sent.
    authority._db.execute('''INSERT INTO checkout_demos
        (meal_id,attempt,finalize_actor_id,finalize_command_id,sender_id,receiver_id,amount_sen,
         reference,initiated_by,created_at,state,dispatch_count) VALUES (?,?,?,?,?,?,?,?,?,?,?,1)''',
        (meal_id, attempt, final_actor, final_command, sender_id, ctx['actor'], share_sen,
         reference, ctx['caller'], authority._now(), 'REQUEST_UNKNOWN'))
    authority._db.execute('INSERT INTO checkout_demo_offsets (meal_id,attempt,offset_sen) VALUES (?,?,?)',
                          (meal_id, attempt, offset))
    return 'PUT', {'attempt': attempt, 'reference': reference, 'pay_sen': pay}


# --- Payback mode: the diner's own exact amount ---

def exact_amount(row):
    """What a diner may know about their own checkout: never whether a notification was seen."""
    if row['checkout_id'] is not None:
        # Confirmed by the bridge at some time. Still right to pay after the checkout ended.
        state = 'READY'
    elif row['state'] == 'REQUEST_UNKNOWN' or (row['state'] == 'NOT_CREATED'
                                               and row['not_created_reason'] == 'REFERENCE_NOT_FOUND'):
        state = 'TRY_AGAIN'
    else:
        state = 'UNAVAILABLE'
    ready = state == 'READY'
    return {'receiver_id': row['receiver_id'], 'share_sen': row['amount_sen'],
            'pay_sen': row['pay_sen'] if ready else None, 'state': state,
            'expires_at': row['expires_at'] if ready else None}


def request_own_exact_amount(authority, credential, meal_id, config, client):
    """A diner's own start: the server picks sender, receiver and amount. At most one PUT or GET."""
    def not_sent(retry_after):
        # Nothing is stored or sent. A refusal is still reported.
        def work():
            ctx = _context(authority, credential, meal_id, config, own=True)
            _decide_payback(ctx, ctx['caller'], _own_share(ctx))
            return next((r for r in ctx['rows'] if r['sender_id'] == ctx['caller']), None)
        row = _transaction(authority, False, work, 'read')
        return {'exact_amount': None if row is None else exact_amount(row), 'retry_after': retry_after}

    if not _wire_slot.acquire(blocking=False):
        return not_sent(2)
    try:
        refused = client.admission()
        if refused is not None:
            return not_sent(refused.get('retry_after'))

        def work():
            ctx = _context(authority, credential, meal_id, config, own=True)
            return (ctx['caller'], *_freeze_multi(authority, ctx, meal_id, config, ctx['caller'], _own_share(ctx), None))
        diner, method, row = _transaction(authority, True, work, 'intent')
        # Recheck current access after releasing the write lock.
        _require(authority.authenticate(credential, meal_id) == (diner, False), 'forbidden')
        _require(not authority._db.in_transaction, 'storage_error')
        observation = client.request(method, row['reference'], row['pay_sen'])

        def store():
            # The session must still hold this seat, or the answer must not carry the amount.
            ctx = _context(authority, credential, meal_id, config, own=True)
            _require(ctx['caller'] == diner, 'forbidden')
            mine = next((r for r in ctx['rows'] if r['attempt'] == row['attempt']), None)
            _require(mine is not None and mine['reference'] == row['reference'] and mine['sender_id'] == diner,
                     'checkout_demo_conflict')
            _apply_observation(authority, ctx, mine, method, observation)
            return exact_amount(mine)
        return {'exact_amount': _transaction(authority, True, store, 'observation'),
                'retry_after': observation.get('retry_after')}
    finally:
        _wire_slot.release()


def _own_share(ctx):
    """What this diner is currently told to pay the organizer, or None."""
    return next((amount for sender, receiver, amount in ctx['suggestions']
                 if sender == ctx['caller'] and receiver == ctx['actor']), None)


def payback_snapshot(authority, credential, meal_id):
    """The snapshot fields of payback mode: two small local reads, never the bridge."""
    def body():
        caller, organizer = authority._authenticate(_verifier(credential), meal_id)
        fields = {'payback_enabled': True}
        if organizer:
            # Changes on a first start, on a retry and when a checkout is found: the page then reads the status again.
            fields['exact_amount_version'] = authority._db.execute(
                'SELECT COALESCE(SUM(dispatch_count),0)+COUNT(checkout_id) FROM checkout_demos WHERE meal_id=?',
                (meal_id,)).fetchone()[0]
            return fields
        found = authority._db.execute(
            '''SELECT d.receiver_id,d.amount_sen,d.amount_sen-o.offset_sen,d.state,d.not_created_reason,d.checkout_id,
                d.expires_at FROM checkout_demos d JOIN checkout_demo_offsets o USING (meal_id,attempt)
                WHERE d.meal_id=? AND d.sender_id=?''', (meal_id, caller)).fetchone()
        if found is not None:
            fields['exact_amount'] = exact_amount(dict(zip(
                ('receiver_id', 'amount_sen', 'pay_sen', 'state', 'not_created_reason', 'checkout_id', 'expires_at'),
                found)))
        return fields
    return authority._run_read(body)
