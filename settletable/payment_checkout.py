"""Optional "Pay with KaiPay": a private link to KaiPay's own page for one share; off by default.

Simulated payments only, and no money on a bill ever changes. The link lets whoever has it press
Pay, so it is handed to the caller once and never stored, logged or put into an error or ``repr``.
Wire contract: https://github.com/KAIYI7/KaiPay/blob/58d7f64e9af773b79182bee69d802250dda53931/docs/integration-api.md#payer-checkout
"""
from dataclasses import dataclass, field
from datetime import datetime
import http.client
import json
import logging
import os
import re
import socket
import threading
import time

from .accounts import GLOBAL_KEY, RateLimiter
from .authority import _require, _wire
from .payment_simulation import (PURPOSE, TERMINAL, KaiPayClient, _pairs, _projection, _select,
                                 _transaction_failure, canonical_uuid, client_reference,
                                 perform_simulation, validate_remote)

ORIGIN_VARIABLE = 'SETTLETABLE_KAIPAY_CHECKOUT_ORIGIN'
SHARE_SECONDS = 15
# KaiPay allows 30 PUT a minute, and one 429 pauses every call, status reads included.
LIMITS = {'share': (1, SHARE_SECONDS), 'total': (20, 60)}
_MAX_RESPONSE_BYTES = 8192

logger = logging.getLogger('settletable.payment_checkout')


def checkout_origin(value):
    """The configured origin of KaiPay's page, or None when the feature is off."""
    if value is None:
        return None
    match = re.fullmatch(r'http://localhost:([1-9][0-9]{0,4})', value) if type(value) is str else None
    if match is None or int(match.group(1)) > 65535:
        raise ValueError('invalid_checkout_configuration')
    return value


def checkout_origin_from_env():
    return checkout_origin(os.environ.get(ORIGIN_VARIABLE))


class CheckoutRefused(Exception):
    """No link this time, and nothing new stored."""
    def __init__(self, code, retry_after=None):
        super().__init__(code)
        self.code = code
        self.retry_after = retry_after


@dataclass(frozen=True, slots=True)
class CheckoutAnswer:
    """What KaiPay said: a link, an observation to store, or a code for no usable answer."""
    link: str | None = field(default=None, repr=False)
    observation: dict | None = None
    refusal: str | None = None
    retry_after: int | None = None


def _retry(retry_after=None):
    return CheckoutAnswer(refusal='checkout_retry', retry_after=retry_after)


def _unavailable():
    return CheckoutAnswer(refusal='checkout_unavailable')


def parse_checkout(data, reference, amount, origin):
    """Check ``data`` of a 200. Raises ValueError for anything that the contract does not describe."""
    if type(data) is not dict or set(data) != {'clientReference', 'amountCents', 'currency', 'checkoutUrl',
                                              'expiresAt', 'payment', 'simulation'}:
        raise ValueError('invalid_checkout_response')
    if (data['clientReference'] != reference or type(data['amountCents']) is not int
            or data['amountCents'] != amount or data['currency'] != 'MYR' or data['simulation'] is not True):
        raise ValueError('invalid_checkout_response')
    link, expires, payment = data['checkoutUrl'], data['expiresAt'], data['payment']
    if payment is not None:
        if link is not None or expires is not None:
            raise ValueError('invalid_checkout_response')
        return CheckoutAnswer(observation={'remote': validate_remote(payment, reference, amount)})
    if (type(link) is not str or type(expires) is not str or not 20 <= len(expires) <= 40
            or datetime.fromisoformat(expires.replace('Z', '+00:00')).tzinfo is None):
        raise ValueError('invalid_checkout_response')
    if not re.fullmatch(re.escape(origin) + r'/pay#[A-Za-z0-9_-]{43}', link):
        logger.warning('KaiPay sent a payment link that does not fit %s. The link was refused.', ORIGIN_VARIABLE)
        return _unavailable()
    return CheckoutAnswer(link=link)


class CheckoutClient(KaiPayClient):
    """The existing client plus the checkout call. One object, so that both kinds of call share the
    four slots, the pause after 429 and the stop after 400, 401 or 403."""
    def __init__(self, config, origin):
        super().__init__(config)
        self.origin = checkout_origin(origin)

    def checkout(self, reference, amount):
        canonical_uuid(reference)
        with self.admission_lock:
            if self.suspended:
                return _unavailable()
            pause = self.retry_not_before - time.monotonic()
        if pause > 0:
            return _retry(int(pause) + 1)
        if not self.slots.acquire(blocking=False):
            return _retry(2)
        try:
            return self._checkout(reference, amount)
        except (OSError, ValueError, http.client.HTTPException, RecursionError):
            return _retry()
        finally:
            self.slots.release()

    def _checkout(self, reference, amount):
        """The same direct, bounded request as ``KaiPayClient.request``, to the checkout route."""
        deadline = time.monotonic() + 5
        sockets = []

        def remaining():
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError()
            return left

        def abort():
            for active in tuple(sockets):
                try:
                    active.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
        timer = None
        try:
            sock = socket.create_connection((self.addresses[0], self.port), timeout=2)
            sockets.append(sock)
            timer = threading.Timer(remaining(), abort)
            timer.daemon = True
            timer.start()
            sock.settimeout(remaining())
            if self.context:
                sock = self.context.wrap_socket(sock, server_hostname=self.url.hostname, do_handshake_on_connect=False)
                sockets.append(sock)
                sock.do_handshake()
                sock.settimeout(remaining())
            connection = http.client.HTTPConnection(self.url.hostname, self.port)
            connection.sock = sock
            connection.request('PUT', '/v1/integrations/checkouts/' + reference,
                               body=json.dumps({'amountCents': amount, 'currency': 'MYR'}, separators=(',', ':')),
                               headers={'Authorization': 'Bearer ' + self.config.credential,
                                        'Content-Type': 'application/json', 'Accept': 'application/json',
                                        'Connection': 'close'})
            sock.settimeout(remaining())
            with connection.getresponse() as response:
                if response.status != 200:
                    return self._refused(response)
                if response.getheader('Content-Type', '').split(';')[0].strip().lower() != 'application/json':
                    raise ValueError('invalid_checkout_response')
                raw = bytearray()
                while not response.isclosed():
                    sock.settimeout(remaining())
                    chunk = response.read1(min(1024, _MAX_RESPONSE_BYTES + 1 - len(raw)))
                    if not chunk:
                        break
                    raw.extend(chunk)
                    if len(raw) > _MAX_RESPONSE_BYTES:
                        raise ValueError('invalid_checkout_response')
                if response.length not in (None, 0):
                    raise ValueError('invalid_checkout_response')
            payload = json.loads(raw, object_pairs_hook=_pairs,
                                 parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
            if type(payload) is not dict or payload.get('success') is not True:
                raise ValueError('invalid_checkout_response')
            return parse_checkout(payload.get('data'), reference, amount, self.origin)
        finally:
            if timer:
                timer.cancel()
            for active in sockets:
                active.close()

    def _refused(self, response):
        status = response.status
        if status == 404:
            return _unavailable()
        if status == 409:
            return CheckoutAnswer(observation={'outcome': 'CONFLICT'})
        retry = response.getheader('Retry-After', '')
        retry = max(1, min(120, int(retry))) if re.fullmatch(r'[0-9]{1,3}', retry) else None
        with self.admission_lock:
            if status in (400, 401, 403):
                self.suspended = True
                return _unavailable()
            if status == 429:
                retry = retry or 1
                self.retry_not_before = max(self.retry_not_before, time.monotonic() + retry)
        return _retry(retry)


class CheckoutLimiter:
    """Bounds the starts that reach KaiPay: one per share in 15 seconds and 20 a minute in total."""
    def __init__(self, clock):
        self._hits = RateLimiter(LIMITS, clock=clock)

    def wait(self, reference):
        """Count one start. Returns 0 when allowed, else the seconds to wait."""
        # The share first, so that repeating one share cannot use up everybody's total.
        wait = self._hits.hit('share', reference)
        if wait:
            return wait
        wait = self._hits.hit('total', GLOBAL_KEY)
        return max(wait, SHARE_SECONDS) if wait else 0


def _store_row(authority, credential, meal_id, participant_id, config, *, no_payment=False):
    """One short transaction for the organizer or the diner themselves: make sure that the share has
    the same row as ``simulation_intent`` creates. ``no_payment``: KaiPay just said that it has no
    payment, so a row that knows no payment and has no conflict goes back to NOT_SENT."""
    attempted = False
    try:
        authority._db.execute('BEGIN IMMEDIATE')
        basis = authority._finalized_allocation(credential, meal_id, participant_id)
        reference = client_reference(config.namespace, basis)
        basis_bytes = _wire(basis)
        row = _select(authority, config, reference)
        if row is None:
            authority._db.execute('''INSERT INTO payment_simulations
                (integration_id,meal_id,finalize_actor_id,finalize_command_id,participant_id,
                 purpose_version,client_reference,basis,outcome) VALUES (?,?,?,?,?,?,?,?,?)''',
                (config.integration_id, meal_id, basis['finalize_actor_id'], basis['finalize_command_id'],
                 participant_id, PURPOSE, reference, basis_bytes,
                 'NO_PAYMENT_NEEDED' if basis['amountCents'] == 0 else 'NOT_SENT'))
        else:
            _require(row[0] == basis_bytes, 'simulation_conflict')
        if no_payment:
            authority._db.execute('''UPDATE payment_simulations SET outcome='NOT_SENT',retry_after=NULL
                WHERE integration_id=? AND client_reference=? AND payment_id IS NULL
                AND outcome IN ('REQUEST_UNKNOWN','REQUEST_UNKNOWN_CHECKED','UNAVAILABLE')''',
                (config.integration_id, reference))
        result = _projection(basis, reference, _select(authority, config, reference)[1:])
        result['exists'] = True
        authority._hook('checkout_before_commit')
        attempted = True
        authority._db.execute('COMMIT')
        authority._hook('checkout_after_commit')
        return result
    except Exception as error:
        _transaction_failure(authority, error, attempted)


def perform_checkout(authority, credential, meal_id, participant_id, config, client, limiter):
    """Start one share. Returns the simulation and the link, which is None when there is nothing to pay."""
    target = (credential, meal_id, participant_id, config)
    intent = _store_row(authority, *target)
    if intent['state'] in TERMINAL:
        return intent, None
    wait = limiter.wait(intent['clientReference'])
    if wait:
        raise CheckoutRefused('rate_limit_exceeded', wait)
    intent = authority.payment_simulation(*target)
    if intent['state'] in TERMINAL:
        return intent, None
    _require(not authority._db.in_transaction, 'storage_error')
    answer = client.checkout(intent['clientReference'], intent['basis']['amountCents'])
    # Access is checked again on every path from here: it may have been revoked during the call.
    if answer.observation is not None:
        return authority.observe_payment_simulation(*target, answer.observation), None
    if answer.link is None:
        authority.payment_simulation(*target)
        if answer.refusal == 'checkout_retry':  # never a shorter wait than the own limit, which counted this start
            raise CheckoutRefused(answer.refusal, max(answer.retry_after or 0, SHARE_SECONDS))
        raise CheckoutRefused(answer.refusal)
    current = _store_row(authority, *target, no_payment=True)
    # Another request may have found the payment meanwhile. Then there is nothing left to pay.
    payable = current['paymentId'] is None and current['state'] not in TERMINAL
    return current, answer.link if payable else None


class _Listening:
    """Passes one status read on and remembers whether KaiPay said that there is no payment."""
    def __init__(self, client):
        self.client = client
        self.no_payment = False

    def request(self, method, reference, amount):
        observation = self.client.request(method, reference, amount)
        self.no_payment = observation.get('outcome') == 'NOT_SENT'
        return observation


def read_status(authority, credential, meal_id, participant_id, config, client):
    """The existing status read. In addition, an unpaid share recovers from an earlier failed read."""
    listening = _Listening(client)
    result = perform_simulation(authority, credential, meal_id, participant_id, config, listening)
    if listening.no_payment and result['paymentId'] is None and result['state'] in ('REQUEST_UNKNOWN', 'UNAVAILABLE'):
        result = _store_row(authority, credential, meal_id, participant_id, config, no_payment=True)
    return result
