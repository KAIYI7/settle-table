"""In-process stub of the experimental bridge integration API (KP-SETTLETABLE-TNG-01 v2.1).

Test fixture only. It follows the design's wire contract and is not the bridge:
- PUT/GET /api/integrations/checkouts/{reference}, Bearer integration credential.
- PUT body exactly {"amountMinor": int, "currency": "MYR"}; reference lookup runs
  before the held-amount check; 201 create, 200 replay, 409 REFERENCE_CONFLICT,
  409 SAME_AMOUNT_HELD, 503 STORE_UNAVAILABLE.
- GET returns the 9-field allowlist or 404 {"error":"REFERENCE_NOT_FOUND"}.
- Every other route 404 {"error":"NOT_FOUND"}; errors are {"error": CODE}.
Control helpers mutate the store in-process (the organizer's bridge actions).

Observed-evidence mode (``observed_amount`` set) follows the KP-SETTLETABLE-TNG-02
v1.3 wire section that the G1 bridge implements: the PUT order for a new reference is
pinned amount (409 OBSERVED_AMOUNT_MISMATCH) -> single use (409
OBSERVED_CHECKOUT_SPENT) -> held amount; a replay of the bound reference still
returns 200 first; success bodies carry one extra key, evidenceMode
"OBSERVED_NOTIFICATION"; evidence is NOTIFICATION_UNVERIFIED. With
``observed_amount=None`` every synthetic byte is unchanged.

Multi-checkout observed mode (``observed_count`` set instead) follows the public
"Multi-checkout observed mode" contract: any amount; for a new reference the count is
checked first (409 OBSERVED_CHECKOUT_SPENT, terminal checkouts still count), then the
held amount (409 SAME_AMOUNT_HELD); OBSERVED_AMOUNT_MISMATCH never occurs. A checkout
holds its amount, against the stub clock, while its payment window is open (even when
manually confirmed) or, unless confirmed, until its review deadline; EXPIRED and
REVIEW_EXPIRED never hold. Times come from a settable stub clock.

Watch mode (``watch_mode=True``) follows the public "Watch mode" contract: only
PUT/GET /api/integrations/watches/{reference} exist, one open watch per amount, 24 hours.
``pay``, ``change`` and ``advance`` stand for the phone and the clock.
"""
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import threading
import uuid

PATH = re.compile(r'/api/integrations/checkouts/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})')
WATCH_PATH = re.compile(PATH.pattern.replace('/checkouts/', '/watches/'))
OPEN = {'AWAITING_PAYMENT', 'PAYMENT_DETECTED', 'AWAITING_VERIFICATION', 'AMBIGUOUS'}


class StubBridge:
    def __init__(self, token, control_nonce=None, observed_amount=None, observed_count=None, watch_mode=False):
        assert observed_amount is None or observed_count is None
        self.watch_mode = watch_mode
        self.watches = {}          # Watch mode only: reference -> watch dict.
        self.token = token
        self.control_nonce = control_nonce
        self.observed_amount = observed_amount
        self.observed_count = observed_count
        self.clock = datetime(2026, 11, 17, 4, 0, 0, tzinfo=timezone.utc)  # Multi mode only.
        self.lock = threading.Lock()
        self.checkouts = {}        # reference -> allowlisted checkout dict
        self.other_holds = set()   # amounts held by non-integration checkouts
        self.calls = []            # (method, path, headers, body)
        self.fail = None           # None | 'store' | 'malformed' | 'drop' | (status, body)
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), self._handler())
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def observed(self):
        return self.observed_amount is not None or self.observed_count is not None

    @property
    def base_url(self):
        return f'http://127.0.0.1:{self.server.server_port}'

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    # --- organizer/bridge-side control (synthetic evidence, review, expiry, loss) ---
    def transition(self, reference, status=None, evidence=None, review_expires_at=None, bump=1):
        with self.lock:
            checkout = self.checkouts[reference]
            if status is not None:
                checkout['status'] = status
            if evidence is not None:
                checkout['evidence'] = evidence
            if review_expires_at is not None:
                checkout['reviewExpiresAt'] = review_expires_at
            checkout['revision'] += bump
            return dict(checkout)

    def simulate_candidate(self, reference):
        return self.transition(reference, 'AWAITING_VERIFICATION', 'SYNTHETIC', '2026-11-17T04:30:00Z')

    def confirm(self, reference):
        if self.observed:
            return self.transition(reference, 'MANUALLY_CONFIRMED', 'NOTIFICATION_UNVERIFIED')
        return self.transition(reference, 'MANUALLY_CONFIRMED', 'SYNTHETIC')

    def observe_notification(self, reference, status='PAYMENT_DETECTED'):
        """Observed mode: a unique in-window wallet notification was matched (no text, no sender)."""
        if self.observed_count is not None:
            with self.lock:
                review = _stamp(_instant(self.checkouts[reference]['expiresAt']) + timedelta(seconds=1800))
            return self.transition(reference, status, 'NOTIFICATION_UNVERIFIED', review)
        return self.transition(reference, status, 'NOTIFICATION_UNVERIFIED', '2026-11-17T04:40:00Z')

    def delayed_notification(self, reference):
        """Multi mode: a notification older than 120 s is stored as DELAYED and never matched.

        The checkout itself does not change, so nothing about it is visible to the client.
        """
        with self.lock:
            return dict(self.checkouts[reference])

    def advance(self, seconds):
        """Multi mode: move the stub clock (the bridge clock) forward."""
        with self.lock:
            self.clock += timedelta(seconds=seconds)
            return {'clock': _stamp(self.clock)}

    def held_amounts(self):
        with self.lock:
            return self._held()

    def _held(self):
        held = set()
        for c in self.checkouts.values():
            if c['status'] in ('EXPIRED', 'REVIEW_EXPIRED'):
                continue
            window = _instant(c['createdAt']) <= self.clock < _instant(c['expiresAt'])
            review = (c['status'] != 'MANUALLY_CONFIRMED' and c['reviewExpiresAt'] is not None
                      and self.clock < _instant(c['reviewExpiresAt']))
            if window or review:
                held.add(c['amountMinor'])
        return held

    def ambiguous(self, reference):
        return self.transition(reference, 'AMBIGUOUS')

    def review_expire(self, reference):
        return self.transition(reference, 'REVIEW_EXPIRED')

    def synthetic_mode(self, reference=None):
        """Browser tests only: from now on answer as a synthetic-only bridge (no evidenceMode key)."""
        with self.lock:
            self.observed_amount = None
            self.observed_count = None
            return {'mode': 'synthetic'}

    def expire(self, reference):
        return self.transition(reference, 'EXPIRED')

    def lose_snapshot(self):
        with self.lock:
            self.checkouts.clear()

    def only(self):
        with self.lock:
            (reference, checkout), = self.checkouts.items()
            return reference, dict(checkout)

    # --- watch mode ---
    def pay(self, amount, times=1):
        """The phone saw this many payments of an amount; only an open watch on it counts them."""
        with self.lock:
            counted = [w for w in self.watches.values() if w['amountMinor'] == amount and self._watching(w)]
            for watch in counted:
                watch['seen'] += times
            return {'counted': len(counted)}

    def change(self, amount):
        """One counted notification of this amount changed afterwards."""
        with self.lock:
            watch = next(w for w in reversed(self.watches.values()) if w['amountMinor'] == amount and w['seen'])
            watch['seen'] -= 1
            watch['unclear'] += 1
            return dict(watch)

    def _watching(self, watch):
        return self.clock < _instant(watch['expiresAt'])

    def _shown_watch(self, watch):
        return {**watch, 'status': 'WATCHING' if self._watching(watch) else 'ENDED'}

    def _put_watch(self, reference, amount):
        known = self.watches.get(reference)
        if known is not None:
            return (200, self._shown_watch(known)) if known['amountMinor'] == amount else (409, {'error': 'REFERENCE_CONFLICT'})
        if amount in self.other_holds or any(w['amountMinor'] == amount and self._watching(w) for w in self.watches.values()):
            return 409, {'error': 'SAME_AMOUNT_HELD'}
        self.watches[reference] = {
            'reference': reference, 'watchId': str(uuid.uuid4()), 'amountMinor': amount, 'status': 'WATCHING', 'seen': 0,
            'unclear': 0, 'createdAt': _stamp(self.clock), 'expiresAt': _stamp(self.clock + timedelta(days=1)),
            'evidenceMode': 'OBSERVED_NOTIFICATION'}
        return 201, dict(self.watches[reference])

    # --- wire contract ---
    def _put(self, reference, raw):
        try:
            body = json.loads(raw, object_pairs_hook=_strict_pairs)
        except ValueError:
            return 400, {'error': 'INVALID_REQUEST'}
        if (type(body) is not dict or set(body) != {'amountMinor', 'currency'} or body['currency'] != 'MYR'
                or type(body['amountMinor']) is not int or not 1 <= body['amountMinor'] <= 1_000_000_000):
            return 400, {'error': 'INVALID_REQUEST'}
        amount = body['amountMinor']
        with self.lock:
            if self.watch_mode:
                return self._put_watch(reference, amount)
            known = self.checkouts.get(reference)
            if known is not None:  # Lookup first: a replay is never blocked by its own hold.
                if known['amountMinor'] != amount:
                    return 409, {'error': 'REFERENCE_CONFLICT'}
                return 200, dict(known)
            if self.observed_count is not None:
                return self._put_multi(reference, amount)
            if self.observed_amount is not None:
                if amount != self.observed_amount:
                    return 409, {'error': 'OBSERVED_AMOUNT_MISMATCH'}
                if self.checkouts:
                    return 409, {'error': 'OBSERVED_CHECKOUT_SPENT'}
            held = {c['amountMinor'] for c in self.checkouts.values() if c['status'] in OPEN} | self.other_holds
            if amount in held:
                return 409, {'error': 'SAME_AMOUNT_HELD'}
            checkout = {'reference': reference, 'checkoutId': str(uuid.uuid4()), 'amountMinor': amount,
                        'status': 'AWAITING_PAYMENT', 'evidence': 'NONE',
                        'createdAt': '2026-11-17T04:00:00.123456789Z', 'expiresAt': '2026-11-17T04:10:00.123456789Z',
                        'reviewExpiresAt': None, 'revision': 1}
            if self.observed_amount is not None:
                checkout['evidenceMode'] = 'OBSERVED_NOTIFICATION'
            self.checkouts[reference] = checkout
            return 201, dict(checkout)

    def _put_multi(self, reference, amount):
        if len(self.checkouts) >= self.observed_count:  # Terminal checkouts still count.
            return 409, {'error': 'OBSERVED_CHECKOUT_SPENT'}
        if amount in self._held() | self.other_holds:
            return 409, {'error': 'SAME_AMOUNT_HELD'}
        checkout = {'reference': reference, 'checkoutId': str(uuid.uuid4()), 'amountMinor': amount,
                    'status': 'AWAITING_PAYMENT', 'evidence': 'NONE', 'createdAt': _stamp(self.clock),
                    'expiresAt': _stamp(self.clock + timedelta(seconds=600)), 'reviewExpiresAt': None,
                    'revision': 1, 'evidenceMode': 'OBSERVED_NOTIFICATION'}
        self.checkouts[reference] = checkout
        return 201, dict(checkout)

    def _get(self, reference):
        with self.lock:
            if self.watch_mode and reference in self.watches:
                return 200, self._shown_watch(self.watches[reference])
            known = self.checkouts.get(reference)
            return (200, dict(known)) if known is not None else (404, {'error': 'REFERENCE_NOT_FOUND'})

    def _handler(self):
        stub = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *args):
                pass

            def _send(self, status, payload, content_type='application/json'):
                raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                self.send_response(status)
                self.send_header('Content-Type', content_type)
                self.send_header('Content-Length', str(len(raw)))
                self.send_header('Connection', 'close')
                self.end_headers()
                self.wfile.write(raw)
                self.close_connection = True

            def _dispatch(self, method):
                raw = self.rfile.read(int(self.headers.get('Content-Length') or 0))
                if stub.control_nonce and self.path.startswith(f'/__control/{stub.control_nonce}/'):
                    return self._send(*stub._control(method, self.path, raw))
                stub.calls.append((method, self.path, dict(self.headers), raw))
                if method not in ('GET', 'PUT'):
                    return self._send(405, {'error': 'METHOD_INVALID'})
                match = (WATCH_PATH if stub.watch_mode else PATH).fullmatch(self.path)
                if self.headers.get('Authorization') != 'Bearer ' + stub.token:
                    return self._send(401, {'error': 'UNAUTHORIZED'})
                if match is None:
                    return self._send(404, {'error': 'NOT_FOUND'})
                if method == 'PUT' and self.headers.get('Content-Type', '').split(';')[0] != 'application/json':
                    return self._send(415, {'error': 'CONTENT_TYPE_INVALID'})
                failure = stub.fail
                if failure == 'drop':
                    self.close_connection = True
                    return
                if failure == 'store':
                    return self._send(503, {'error': 'STORE_UNAVAILABLE'})
                if failure == 'malformed':
                    return self._send(200, b'{"reference":"x"}')
                if isinstance(failure, tuple):
                    return self._send(*failure)
                status, payload = stub._put(match.group(1), raw) if method == 'PUT' else stub._get(match.group(1))
                return self._send(status, payload)

            def do_PUT(self):
                self._dispatch('PUT')

            def do_GET(self):
                self._dispatch('GET')

            def do_POST(self):
                self._dispatch('POST')

        return Handler

    def _control(self, method, path, raw):
        """Browser-test control channel; requires a per-run random nonce."""
        action = path.rsplit('/', 1)[-1]
        if action == 'state' and method == 'GET':
            with self.lock:
                return 200, {'checkouts': list(self.checkouts.values()),
                             'calls': [[m, p] for m, p, _, _ in self.calls]}
        if method != 'POST':
            return 405, {'error': 'METHOD_INVALID'}
        if self.watch_mode:
            body = json.loads(raw)
            if action == 'fail':
                self.fail = body['fail']
                return 200, {}
            return 200, {'pay': self.pay, 'change': self.change, 'advance': self.advance}[action](*body['args'])
        with self.lock:
            if not self.checkouts:
                return 409, {'error': 'NO_CHECKOUT'}
            reference = list(self.checkouts)[-1]  # The most recently created checkout.
            seconds = None
            if raw:  # Multi mode: {"reference": ...} names one checkout; {"seconds": n} moves the clock.
                body = json.loads(raw)
                if action == 'advance':
                    seconds = body['seconds']
                else:
                    reference = body['reference']
                    if reference not in self.checkouts:
                        return 404, {'error': 'REFERENCE_NOT_FOUND'}
        actions = {'candidate': self.simulate_candidate, 'confirm': self.confirm, 'expire': self.expire}
        if self.observed_count is not None:
            if action == 'advance' and seconds is not None:
                return 200, self.advance(seconds)
            actions = {'notification': self.observe_notification, 'confirm': self.confirm, 'expire': self.expire,
                       'ambiguous': self.ambiguous, 'review-expire': self.review_expire,
                       'delayed': self.delayed_notification}
        elif self.observed_amount is not None:
            actions = {'notification': self.observe_notification, 'confirm': self.confirm, 'expire': self.expire,
                       'ambiguous': self.ambiguous, 'review-expire': self.review_expire,
                       'synthetic-mode': self.synthetic_mode}
        if action not in actions:
            return 404, {'error': 'NOT_FOUND'}
        return 200, actions[action](reference)


def _stamp(moment):
    return moment.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _instant(value):
    return datetime.fromisoformat(value)


def _strict_pairs(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError('duplicate')
        out[key] = value
    return out
