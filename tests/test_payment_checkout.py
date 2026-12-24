"""Pay with KaiPay: who may start, what is stored, and that the link reaches nobody else. Off by default.

KaiPay is played by a real loopback HTTP server. Test values only.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import logging
import os
from pathlib import Path
import re
import socket
import sqlite3
import tempfile
import threading
import time
import traceback
import unittest
from unittest.mock import patch
import uuid

from settletable import admin, payment_checkout
from settletable.accounts import AccountConfig, ACCOUNT_COOKIE
from settletable.authority import AccountCredential, Authority, Participant, RevokeSession
from settletable.payment_checkout import CheckoutAnswer, CheckoutClient, CheckoutLimiter, parse_checkout
from settletable.payment_events import WebhookConfig
from settletable.payment_simulation import KaiPayClient
from settletable.transport import SettleTableApp
import test_payment_events as events
import test_payment_simulation as sim
from test_transport import TransportTestClient

ORIGIN = 'http://localhost:28081'
TOKEN = 'Zz_-' + 'q' * 39
LINK = f'{ORIGIN}/pay#{TOKEN}'
REFERENCE = '27b7b67c-4b28-5980-9590-323b95d1fe33'


def path(who='B', meal='meal', route='payment-checkout'):
    return f'/api/meals/{meal}/participants/{who}/{route}'


class FakeKaiPay:
    """KaiPay's integration API as documented, plus ``answer`` to replace the next answers."""
    def __init__(self):
        fake = self
        self.calls, self.payments, self.answer, self.before = [], {}, None, None

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def handle_any(self):
                length = int(self.headers.get('Content-Length', 0))
                body = json.loads(self.rfile.read(length)) if length else None
                _, _, _, kind, reference = self.path.split('/')
                fake.calls.append((self.command, kind, reference))
                fake.last = (dict(self.headers), body)
                if fake.before:
                    fake.before()
                status, headers, raw = (fake.answer or fake.documented)(self.command, kind, reference, body)
                try:
                    self.send_response(status)
                    for name, value in {'Content-Type': 'application/json', **headers}.items():
                        self.send_header(name, value)
                    self.end_headers()
                    self.wfile.write(raw)
                except OSError:
                    pass
            do_GET = do_PUT = handle_any
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.server.daemon_threads = True
        self.origin = f'http://127.0.0.1:{self.server.server_port}'
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def pay(self, reference, status='AUTHORIZED', version=2, amount=1234):
        self.payments[reference] = {'clientReference': reference, 'paymentId': sim.PAYMENT, 'amountCents': amount,
                                    'currency': 'MYR', 'status': status, 'version': version, 'simulation': True,
                                    'updatedAt': '2026-10-28T04:00:02Z'}

    def documented(self, method, kind, reference, body):
        if method == 'PUT' and kind == 'payments' and reference not in self.payments:
            self.pay(reference, 'PROCESSING', 1)
        payment = self.payments.get(reference)
        if kind == 'checkouts':
            return ok(checkout(reference, body['amountCents'], payment=payment))
        return ok(payment) if payment else (404, {}, b'{"success":false,"status":404,"code":"NOT_FOUND"}')


def ok(data):
    return 200, {}, json.dumps({'success': True, 'message': 'OK', 'data': data, 'timestamp': 'now'}).encode()


def checkout(reference=REFERENCE, amount=1234, payment=None, **changes):
    data = {'clientReference': reference, 'amountCents': amount, 'currency': 'MYR',
            'checkoutUrl': None if payment else LINK, 'expiresAt': None if payment else '2026-12-24T12:30:00Z',
            'payment': payment, 'simulation': True}
    data.update(changes)
    return data


def refuse(status, code='X', **headers):
    return lambda *_: (status, headers, json.dumps({'success': False, 'status': status, 'code': code}).encode())


class CheckoutCase(unittest.TestCase):
    finalize = sim.SimulationTests.finalize
    intent = sim.SimulationTests.intent

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'checkout.sqlite'
        self.now = events.T
        self.authority = Authority(self.path, clock=lambda: self.now)
        self.addCleanup(lambda: self.authority.close())
        grants = self.authority.bootstrap('meal', (Participant('A', 'Organizer', True), Participant('B', 'Diner'),
                                                   Participant('C', 'Managed')))
        self.credentials = {s.participant_id: s.credential for s in grants.sessions}
        self.kaipay = FakeKaiPay()
        self.addCleanup(self.kaipay.close)
        self.cfg = sim.config(self.kaipay.origin)
        self.log = []
        records = logging.Handler()
        records.emit = lambda record: self.log.append(records.format(record))
        logging.getLogger('settletable').addHandler(records)
        self.addCleanup(logging.getLogger('settletable').removeHandler, records)
        self.app = self.make_app()
        self.client = TransportTestClient(self.app)

    def make_app(self, origin=ORIGIN, **options):
        app = SettleTableApp(self.path, clock=lambda: self.now, simulation_config=self.cfg,
                             payment_checkout_origin=origin, logger=self.log.append, **options)
        self.addCleanup(app.close)
        return app

    def bearer(self, who):
        return {'HTTP_AUTHORIZATION': 'Bearer ' + self.credentials[who]}

    def start(self, who='B', share='B', client=None, headers=None, body=None):
        result = (client or self.client).post(path(share), {} if body is None else body, headers or self.bearer(who))
        return result['status'], json.loads(result['body']), result['headers']

    def status(self, who='B', share='B', client=None):
        result = (client or self.client).get(path(share, route='payment-simulation'), self.bearer(who))
        return result['status'], json.loads(result['body'])

    def rows(self):
        return self.authority._db.execute(
            'SELECT participant_id,payment_id,payment_status,outcome,retry_after FROM payment_simulations').fetchall()

    def dump(self, without=()):
        with closing(sqlite3.connect(self.path)) as db:
            tables = [t for (t,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
            return {t: list(map(repr, db.execute(f'SELECT * FROM "{t}"'))) for t in tables if t not in without}

    def limit_is_unused(self):
        return not self.app.payment_checkout_limiter._hits._hits


class ConfigurationTests(unittest.TestCase):
    def test_absent_is_off_and_only_the_exact_form_is_accepted(self):
        def load(value):
            with patch.dict(os.environ, {} if value is None else {payment_checkout.ORIGIN_VARIABLE: value}, clear=True):
                return payment_checkout.checkout_origin_from_env()
        self.assertIsNone(load(None))
        for port in ('1', '80', '28081', '65535'):
            self.assertEqual(load(f'http://localhost:{port}'), f'http://localhost:{port}')
        for value in ('', ' ', '0', '1', 'http://localhost', 'http://localhost:', 'http://localhost:0', 'http://localhost:65536',
                      'http://localhost:028081', 'http://localhost:28081/', 'http://localhost:28081/pay', ' http://localhost:28081',
                      'http://localhost:28081\n', 'https://localhost:28081', 'http://127.0.0.1:28081', 'HTTP://localhost:28081',
                      'http://LOCALHOST:28081', 'http://localhost.:28081', 'http://x@localhost:28081', 'http://localhost:28081#',
                      'http://localhost:28081,http://localhost:28082', 'http://localhost:\u0661', 'http://example.org:28081'):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, '^invalid_checkout_configuration$'):
                load(value)

    def test_startup(self):
        setting = {payment_checkout.ORIGIN_VARIABLE: ORIGIN}
        for env in (setting, {**setting, 'SETTLETABLE_KAIPAY_ENABLED': '0'},
                    {**events.SIMULATION_ENV, payment_checkout.ORIGIN_VARIABLE: ''},
                    {**events.SIMULATION_ENV, payment_checkout.ORIGIN_VARIABLE: ORIGIN + '/'}):
            with self.subTest(env=env), patch.dict(os.environ, env, clear=True), \
                    self.assertRaisesRegex(ValueError, '^invalid_checkout_configuration$'):
                SettleTableApp('unused.sqlite')
        with patch.dict(os.environ, {**events.SIMULATION_ENV, **setting}, clear=True):
            app = SettleTableApp('unused.sqlite')
            self.assertEqual((app.payment_checkout_origin, type(app.simulation_client)), (ORIGIN, CheckoutClient))
        with patch.dict(os.environ, events.SIMULATION_ENV, clear=True):
            app = SettleTableApp('unused.sqlite')
            self.assertEqual((app.payment_checkout_origin, type(app.simulation_client)), (None, KaiPayClient))


class AnswerTests(unittest.TestCase):
    """The strict check of ``data``."""
    def parse(self, data):
        return parse_checkout(data, REFERENCE, 1234, ORIGIN)

    def payment(self, **changes):
        return {'clientReference': REFERENCE, 'paymentId': sim.PAYMENT, 'amountCents': 1234, 'currency': 'MYR',
                'status': 'AUTHORIZED', 'version': 2, 'simulation': True, 'updatedAt': '2026-10-28T04:00:02Z', **changes}

    def test_a_link_or_a_payment(self):
        self.assertEqual(self.parse(checkout()).link, LINK)
        self.assertEqual(self.parse(checkout(expiresAt='2026-12-24T12:30:00.123456789Z')).link, LINK)
        paid = self.parse(checkout(payment=self.payment()))
        self.assertEqual((paid.link, paid.observation), (None, {'remote': self.payment()}))

    def test_everything_else_is_refused(self):
        bad = [None, [], 'x', {}, {**checkout(), 'extra': 1},
               *({k: v for k, v in checkout().items() if k != name} for name in checkout())]
        bad += [checkout(**change) for change in (
            {'clientReference': str(uuid.uuid4())}, {'clientReference': REFERENCE.upper()}, {'clientReference': None},
            {'amountCents': 1235}, {'amountCents': 1234.0}, {'amountCents': '1234'}, {'amountCents': None},
            {'currency': 'USD'}, {'currency': None}, {'simulation': False}, {'simulation': 1}, {'simulation': None},
            {'checkoutUrl': None}, {'checkoutUrl': 5}, {'checkoutUrl': [LINK]}, {'expiresAt': None}, {'expiresAt': 1798000000},
            {'expiresAt': '2026-12-24T12:30:00'}, {'expiresAt': 'soon'}, {'expiresAt': '2026-13-24T12:30:00Z'},
            {'checkoutUrl': None, 'expiresAt': None})]
        bad += [checkout(payment=self.payment(), checkoutUrl=LINK), checkout(payment=self.payment(), expiresAt='2026-12-24T12:30:00Z'),
                checkout(payment=self.payment(), checkoutUrl=LINK, expiresAt='2026-12-24T12:30:00Z'),
                checkout(payment={}), checkout(payment=self.payment(amountCents=1)), checkout(payment=self.payment(extra=1)),
                checkout(payment=self.payment(clientReference=str(uuid.uuid4())))]
        for data in bad:
            with self.subTest(data=data), self.assertRaises(ValueError) as caught:
                self.parse(data)
            self.assertNotIn(TOKEN, ''.join(traceback.format_exception(caught.exception)))

    def test_a_link_that_does_not_fit_the_setting_is_refused_and_logged_without_it(self):
        for link in (LINK[:-1], LINK + 'q', f'http://localhost:28082/pay#{TOKEN}', f'https://localhost:28081/pay#{TOKEN}',
                     f'http://127.0.0.1:28081/pay#{TOKEN}', f'http://localhost:28081.example.org/pay#{TOKEN}',
                     f'http://localhost:28081@example.org/pay#{TOKEN}', f'{ORIGIN}/pay/#{TOKEN}', f'{ORIGIN}/pay?x#{TOKEN}',
                     f'{ORIGIN}/other#{TOKEN}', f'{ORIGIN}/pay#{TOKEN[:-1]}=', f'{ORIGIN}/pay#{TOKEN[:-1]}.', LINK + '\n',
                     ' ' + LINK, f'javascript:alert(1)//{TOKEN}', ''):
            with self.subTest(link=link), self.assertLogs('settletable.payment_checkout', 'WARNING') as logs:
                self.assertEqual(self.parse(checkout(checkoutUrl=link)), CheckoutAnswer(refusal='checkout_unavailable'))
                self.assertEqual(len(logs.output), 1)
                self.assertNotIn(TOKEN[:20], logs.output[0])
                self.assertIn(payment_checkout.ORIGIN_VARIABLE, logs.output[0])

    def test_the_link_is_not_in_repr(self):
        self.assertNotIn(TOKEN, repr(self.parse(checkout())) + str(self.parse(checkout())))


class WhoMayStartTests(CheckoutCase):
    def test_a_diner_starts_their_own_share(self):
        self.finalize()
        status, body, headers = self.start()
        self.assertEqual(status, 200)
        self.assertEqual(set(body), {'ok', 'checkout_url', 'payment_simulation'})
        self.assertEqual(body['checkout_url'], LINK)
        self.assertEqual(headers['Cache-Control'], 'no-store')
        shown = body['payment_simulation']
        self.assertEqual((shown['state'], shown['exists'], shown['paymentId'], shown['basis']['amountCents']),
                         ('NOT_SENT', True, None, 1234))
        self.assertEqual(self.kaipay.calls, [('PUT', 'checkouts', shown['clientReference'])])
        sent, body = self.kaipay.last
        self.assertEqual(body, {'amountCents': 1234, 'currency': 'MYR'})
        self.assertEqual(sent['Authorization'], 'Bearer ' + self.cfg.credential)
        self.assertEqual(set(sent) & {'Cookie', 'Origin', 'X-Merchant-Id'}, set())
        self.assertEqual(self.rows(), [('B', None, None, 'NOT_SENT', None)])

    def test_an_organizer_starts_for_a_diner_and_a_managed_one_has_nothing_to_pay(self):
        self.finalize()
        self.assertEqual(self.start('A', 'B')[1]['checkout_url'], LINK)
        for share in ('A', 'C'):  # neither ate anything
            status, body, _ = self.start('A', share)
            self.assertEqual((status, body['checkout_url'], body['payment_simulation']['state']), (200, None, 'NO_PAYMENT_NEEDED'))
        self.assertEqual(len(self.kaipay.calls), 1)
        self.assertEqual([row[3] for row in sorted(self.rows())], ['NO_PAYMENT_NEEDED', 'NOT_SENT', 'NO_PAYMENT_NEEDED'])

    def test_everybody_else_is_refused_without_a_trace(self):
        self.finalize()
        other = self.authority.bootstrap('other', (Participant('B', 'Elsewhere', True),))
        self.credentials['elsewhere'] = other.sessions[0].credential
        before = self.dump()
        cases = [(self.start('B', 'A'), 403, 'forbidden'), (self.start('C', 'B'), 403, 'forbidden'),
                 (self.start('elsewhere', 'B'), 401, 'invalid_session'), (self.start('A', 'nobody'), 404, 'participant_not_found'),
                 (self.start(headers={'HTTP_ORIGIN': 'http://localhost:8000'}), 401, 'invalid_session'),
                 (self.start(headers={**self.bearer('B'), 'HTTP_X_SETTLETABLE_ACTION': ''}), 400, 'missing_action_header'),
                 (self.start(headers={'HTTP_COOKIE': 'settletable_session=' + self.credentials['B'],
                                      'HTTP_ORIGIN': ORIGIN}), 403, 'origin_mismatch'),
                 (self.start(body={'amountCents': 1}), 400, 'invalid_input'), (self.start(body=[]), 400, 'invalid_input')]
        for number, ((status, body, _), wanted, error) in enumerate(cases):
            with self.subTest(number=number):
                self.assertEqual((status, body['error']), (wanted, error))
        self.assertEqual(self.client.get(path(), self.bearer('B'))['status'], 404)
        self.assertEqual((self.dump(), self.kaipay.calls, self.limit_is_unused()), (before, [], True))

    def test_expired_revoked_and_inactive(self):
        self.finalize()
        self.authority.apply(self.credentials['A'], 'meal', RevokeSession('revoke-b', 4, 'B'))
        self.assertEqual(self.start()[0], 401)
        self.authority._db.execute("UPDATE participants SET active=0 WHERE meal_id='meal' AND id='C'")
        self.assertEqual(self.start('A', 'C')[1]['error'], 'participant_inactive')
        self.now += 3600
        self.assertEqual(self.start('A', 'B')[0], 401)
        self.assertEqual((self.rows(), self.kaipay.calls, self.limit_is_unused()), ([], [], True))

    def test_a_draft_cannot_be_paid(self):
        status, body, _ = self.start()
        self.assertEqual((status, body['error']), (409, 'meal_not_finalized'))
        self.assertEqual((self.rows(), self.kaipay.calls, self.limit_is_unused()), ([], [], True))

    def test_the_seat_of_an_account_works(self):
        self.finalize()
        config = AccountConfig.from_env('http://localhost:8000', {'SETTLETABLE_ACCOUNTS_ENABLED': '1'})
        client = TransportTestClient(self.make_app(account_config=config))
        grant = self.authority.register_password_account('diner@example.org', 'test value for a diner', 'Diner')
        self.authority.bind_meal_membership(AccountCredential(grant.token), self.credentials['B'], 'meal')
        cookie = {'HTTP_COOKIE': f'{ACCOUNT_COOKIE}={grant.token}', 'HTTP_ORIGIN': 'http://localhost:8000'}
        self.assertEqual(self.start(client=client, headers=cookie)[1]['checkout_url'], LINK)
        self.assertEqual(self.start(share='A', client=client, headers=cookie)[0], 403)

    def test_a_cookie_session_with_the_right_origin_works(self):
        self.finalize()
        cookie = {'HTTP_COOKIE': 'settletable_session=' + self.credentials['B'], 'HTTP_ORIGIN': 'http://localhost:8000'}
        self.assertEqual(self.start(headers=cookie)[0], 200)


class AnswerTableTests(CheckoutCase):
    """Every row of the table in docs/payment-simulation.md."""
    def setUp(self):
        super().setUp()
        self.finalize()

    def refused(self, error, status=503, client=None):
        got, body, headers = self.start(client=client)
        self.assertEqual((got, body['error']), (status, error))
        self.assertNotIn('checkout_url', body)
        self.assertEqual(self.rows(), [('B', None, None, 'NOT_SENT', None)])
        return body, headers

    def test_a_payment_is_stored_as_today(self):
        reference = self.intent(create=False)['clientReference']
        for status, version, state, code in (('PROCESSING', 1, 'PENDING', 202), ('AUTHORIZED', 2, 'AUTHORIZED', 200)):
            self.kaipay.pay(reference, status, version)
            got, body, _ = self.start()
            self.assertEqual((got, body['checkout_url'], body['payment_simulation']['state']), (code, None, state))
            self.assertEqual(self.rows(), [('B', sim.PAYMENT, status, state, None)])
            self.now += 15

    def test_a_final_share_needs_no_call_and_no_limit(self):
        self.kaipay.pay(self.intent(create=False)['clientReference'], 'DECLINED')
        self.start()
        self.kaipay.calls.clear()
        for _ in range(3):
            status, body, _ = self.start()
            self.assertEqual((status, body['checkout_url'], body['payment_simulation']['state']), (200, None, 'DECLINED'))
        self.assertEqual(self.kaipay.calls, [])

    def test_lost_and_malformed_answers(self):
        good = checkout(self.intent(create=False)['clientReference'])
        raw = ok(good)[2]
        answers = {
            'lost': (200, {'Content-Length': str(len(raw) + 10)}, raw), 'not json': (200, {}, b'{'), 'empty': (200, {}, b''),
            'html': (200, {'Content-Type': 'text/html'}, raw), 'too long': (200, {}, raw + b' ' * 8192),
            'duplicate field': (200, {}, raw.replace(b'"simulation": true', b'"simulation": true, "simulation": true')),
            'duplicate envelope': (200, {}, raw.replace(b'"success": true', b'"success": true, "success": true')),
            'NaN': (200, {}, raw.replace(b'"now"', b'NaN')), 'not a success': (200, {}, raw.replace(b'true', b'false', 1)),
            'list': (200, {}, b'[]'), 'deep': (200, {}, b'[' * 8000), 'missing field': ok({k: v for k, v in good.items() if k != 'payment'}),
            'extra field': ok({**good, 'note': 1}), 'amount': ok({**good, 'amountCents': 1}),
            'reference': ok({**good, 'clientReference': REFERENCE}), 'neither': ok({**good, 'checkoutUrl': None, 'expiresAt': None}),
            'both': ok({**good, 'payment': {}}), 'redirect': (307, {'Location': 'http://example.invalid/'}, b''),
            '500': refuse(500)(), '204': (204, {}, b'')}
        for name, answer in answers.items():
            self.kaipay.answer = lambda *_, answer=answer: answer
            with self.subTest(name=name):
                self.assertEqual(self.refused('checkout_retry')[0]['retry_after'], 15)
            self.now += 15
        self.assertEqual(len(self.kaipay.calls), len(answers))  # never repeated automatically
        self.kaipay.answer = None
        self.assertEqual(self.start()[0], 200)

    def test_503_keeps_its_retry_time_and_429_pauses_every_call(self):
        self.kaipay.answer = refuse(503, 'TEMPORARILY_UNAVAILABLE', **{'Retry-After': '40'})
        body, headers = self.refused('checkout_retry')
        self.assertEqual((body['retry_after'], headers['Retry-After']), (40, '40'))
        self.now += 15
        self.kaipay.answer = refuse(429, 'RATE_LIMITED', **{'Retry-After': '30'})
        self.assertEqual(self.refused('checkout_retry')[0]['retry_after'], 30)
        self.now += 15
        self.kaipay.answer = None
        self.assertIn(self.refused('checkout_retry')[0]['retry_after'], (29, 30, 31))
        self.assertEqual(self.status()[1]['payment_simulation']['state'], 'UNAVAILABLE')
        self.assertEqual(len(self.kaipay.calls), 2)

    def test_no_free_slot(self):
        slots = self.app.simulation_client.slots
        for _ in range(4):
            slots.acquire()
        self.assertEqual(self.refused('checkout_retry')[0]['retry_after'], 15)  # not 2: the own limit counted it
        self.assertEqual(self.kaipay.calls, [])
        slots.release()
        self.now += 15
        self.assertEqual(self.start()[0], 200)
        self.assertTrue(slots.acquire(blocking=False))  # given back

    def test_switched_off_in_kaipay_or_another_page(self):
        self.kaipay.answer = refuse(404, 'CHECKOUT_UNAVAILABLE')
        self.refused('checkout_unavailable')
        self.now += 15
        wrong = f'http://localhost:9/pay#{TOKEN}'
        self.kaipay.answer = lambda method, kind, reference, body: ok(checkout(reference, checkoutUrl=wrong))
        self.refused('checkout_unavailable')
        self.assertEqual(sum(payment_checkout.ORIGIN_VARIABLE in line for line in self.log), 1)
        self.kaipay.answer = None
        self.assertEqual(self.status()[1]['payment_simulation']['state'], 'NOT_SENT')  # reads go on
        self.now += 15
        self.assertEqual(self.start()[0], 200)

    def test_400_401_and_403_stop_every_call(self):
        for status in (400, 401, 403):
            app = self.make_app()
            client = TransportTestClient(app)
            self.kaipay.calls.clear()
            with self.subTest(status=status):
                self.kaipay.answer = refuse(status)
                self.refused('checkout_unavailable', client=client)
                self.kaipay.answer = None
                self.now += 15
                self.refused('checkout_unavailable', client=client)
                self.assertEqual(self.status(client=client)[1]['payment_simulation']['state'], 'UNAVAILABLE')
                self.assertEqual(len(self.kaipay.calls), 1)
                self.authority._db.execute("UPDATE payment_simulations SET outcome='NOT_SENT'")

    def test_a_stop_from_a_status_read_also_stops_checkouts(self):
        self.start()
        self.kaipay.answer = refuse(401)
        self.status()
        self.now += 15
        status, body, _ = self.start()
        self.assertEqual((status, body['error'], len(self.kaipay.calls)), (503, 'checkout_unavailable', 2))

    def test_409_is_a_conflict(self):
        self.kaipay.answer = refuse(409, 'IDEMPOTENCY_CONFLICT')
        status, body, _ = self.start()
        self.assertEqual((status, body['checkout_url'], body['payment_simulation']['state']), (200, None, 'CONFLICT'))
        self.kaipay.answer = None
        self.status()  # KaiPay says 404 now; a conflict stays
        self.assertEqual(self.rows(), [('B', None, None, 'CONFLICT', None)])
        self.assertEqual(self.start()[1]['payment_simulation']['state'], 'CONFLICT')

    def test_own_limit(self):
        self.start()
        status, body, headers = self.start()
        self.assertEqual((status, body['error'], body['retry_after'], headers['Retry-After']), (429, 'rate_limit_exceeded', 15, '15'))
        self.now += 14
        self.assertEqual(self.start('A')[1]['retry_after'], 1)  # per share, whoever asks
        self.now += 1
        self.assertEqual(self.start()[0], 200)
        self.assertEqual(len(self.kaipay.calls), 2)

    def test_setting_absent(self):
        client = TransportTestClient(self.make_app(origin=None))
        before = self.dump()
        plain = SettleTableApp(self.path, clock=lambda: self.now)  # not even the simulation
        self.addCleanup(plain.close)
        for app_client in (client, TransportTestClient(plain)):
            self.assertEqual(app_client.post(path(), {})['status'], 401)
            self.assertEqual(app_client.post(path(meal='other'), {}, self.bearer('B'))['status'], 401)
            status, body, _ = self.start(client=app_client)
            self.assertEqual((status, body['error']), (503, 'checkout_disabled'))
        self.assertEqual((self.dump(), self.kaipay.calls), (before, []))
        def snapshot(which):
            return json.loads(which.get('/api/meals/meal/snapshot', self.bearer('B'))['body'])
        off, on = snapshot(client), snapshot(self.client)
        self.assertNotIn('payment_checkout_enabled', off)
        self.assertIs(on.pop('payment_checkout_enabled'), True)
        self.assertEqual(on, off)


class LimitTests(CheckoutCase):
    def test_twenty_a_minute_in_total(self):
        limiter = CheckoutLimiter(lambda: self.now)
        self.assertEqual([limiter.wait(f'share-{n}') for n in range(20)], [0] * 20)
        self.assertEqual(limiter.wait('share-20'), 60)
        self.now += 50
        self.assertEqual(limiter.wait('share-21'), 15)  # that share's own wait is longer
        self.now += 10
        self.assertEqual(limiter.wait('share-22'), 0)

    def test_the_route_uses_the_total(self):
        self.finalize()
        for n in range(20):
            self.assertEqual(self.app.payment_checkout_limiter.wait(f'share-{n}'), 0)
        status, body, _ = self.start()
        self.assertEqual((status, body['error'], self.kaipay.calls), (429, 'rate_limit_exceeded', []))

    def test_repeating_one_share_never_stops_the_reads_of_another(self):
        self.finalize()
        self.intent('A')
        self.assertEqual([self.start()[0] for _ in range(60)], [200] + [429] * 59)
        self.assertEqual(len(self.kaipay.calls), 1)
        # Another share still starts, and KaiPay is still asked about others.
        self.assertEqual(self.app.payment_checkout_limiter.wait('another share'), 0)
        self.assertEqual(self.status()[0], 200)
        self.assertEqual(self.kaipay.calls[-1][0], 'GET')


class RequestTests(unittest.TestCase):
    """The time limits, the pinned address and the clean-up of one request."""
    def serve(self, answer):
        listener = socket.create_server(('127.0.0.1', 0))
        self.addCleanup(listener.close)

        def run():
            try:
                connection = listener.accept()[0]
                with connection:
                    request = b''
                    while not request.endswith(b'"MYR"}'):  # closing with unread data would reset the connection
                        part = connection.recv(65536)
                        if not part:
                            return
                        request += part
                    answer(connection)
            except OSError:
                pass  # the client gave up, as it should
        threading.Thread(target=run, daemon=True).start()
        opened, real = [], socket.create_connection

        def connect(address, timeout=None):
            opened.append((address, timeout, real(address, timeout=timeout)))
            return opened[-1][2]
        port = listener.getsockname()[1]
        client = CheckoutClient(sim.config(f'http://localhost:{port}'), ORIGIN)
        client.addresses = ('127.0.0.1',)  # as pinned at startup, whatever localhost means now
        with patch.object(payment_checkout.socket, 'create_connection', connect):
            started = time.monotonic()
            result = client.checkout(REFERENCE, 1234)
        took = time.monotonic() - started
        ((address, timeout, used),) = opened
        self.assertEqual((address, timeout), (('127.0.0.1', port), 2))
        self.assertEqual(used.fileno(), -1)  # closed
        self.assertTrue(all(client.slots.acquire(blocking=False) for _ in range(4)))
        return result, took

    def test_a_slow_answer_in_time_is_accepted(self):
        raw = ok(checkout())[2]

        def answer(connection):
            time.sleep(0.6)
            connection.sendall(b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n' % len(raw) + raw)
        self.assertEqual(self.serve(answer)[0].link, LINK)

    def test_an_answer_that_trickles_ends_after_five_seconds(self):
        def answer(connection):
            connection.sendall(b'HTTP/1.1 200 OK\r\nX-Slow: ')
            for _ in range(40):
                time.sleep(0.25)
                connection.sendall(b'x')
        result, took = self.serve(answer)
        self.assertEqual(result, CheckoutAnswer(refusal='checkout_retry'))
        self.assertTrue(4.5 < took < 6.5, took)


class StorageTests(CheckoutCase):
    def setUp(self):
        super().setUp()
        self.finalize()

    def test_revoked_while_kaipay_answers_gets_no_link(self):
        for name, answer in (('link', None), ('retry', refuse(500)), ('off', refuse(404)), ('conflict', refuse(409))):
            self.kaipay.answer = answer
            self.kaipay.before = lambda: self.revoke()
            with self.subTest(name=name):
                status, body, _ = self.start()
                self.assertEqual((status, body['error']), (401, 'invalid_session'))
                self.assertNotIn('checkout_url', body)
                self.assertEqual(self.rows(), [('B', None, None, 'NOT_SENT', None)])
            self.now += 15
            self.kaipay.before = None
            self.authority._db.execute("UPDATE sessions SET revoked=0")

    def test_revoked_just_before_the_call_means_no_call(self):
        limiter = self.app.payment_checkout_limiter
        with patch.object(limiter, 'wait', side_effect=lambda _: self.revoke() or 0):
            self.assertEqual(self.start()[0], 401)
        self.assertEqual(self.kaipay.calls, [])

    def revoke(self):
        with closing(sqlite3.connect(self.path, isolation_level=None)) as db:
            db.execute("UPDATE sessions SET revoked=1 WHERE participant_id='B'")

    def test_no_lock_during_the_call_and_one_row_for_two_starts(self):
        entered, released = threading.Event(), threading.Event()
        self.kaipay.before = lambda: (entered.set(), released.wait(timeout=10))
        barrier = threading.Barrier(2)

        def start(who):
            self.app.get_authority()
            barrier.wait(timeout=10)
            try:
                return self.start(who)[0]
            finally:
                self.app.close()
        with ThreadPoolExecutor(max_workers=2) as pool:
            both = [pool.submit(start, who) for who in ('A', 'B')]
            self.assertTrue(entered.wait(timeout=10))
            with closing(sqlite3.connect(self.path, isolation_level=None, timeout=0)) as db:
                deadline = time.monotonic() + 5  # the other start may be writing for a moment
                while True:
                    try:
                        db.execute('BEGIN IMMEDIATE')
                        break
                    except sqlite3.OperationalError:
                        self.assertLess(time.monotonic(), deadline)
                        time.sleep(0.01)
                db.execute('ROLLBACK')
            released.set()
            self.assertEqual(sorted(f.result(timeout=10) for f in both), [200, 429])
        self.assertEqual((len(self.rows()), len(self.kaipay.calls)), (1, 1))

    def test_first_rows_at_the_same_time(self):
        barrier = threading.Barrier(4)

        def store(_):
            authority = Authority(self.path, clock=lambda: self.now)
            try:
                barrier.wait(timeout=10)
                return payment_checkout._store_row(authority, self.credentials['B'], 'meal', 'B', self.cfg)['clientReference']
            finally:
                authority.close()
        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(len(set(pool.map(store, range(4)))), 1)
        self.assertEqual(len(self.rows()), 1)

    def test_old_and_new_route_share_one_reference_row_and_payment(self):
        with closing(sqlite3.connect(self.path)) as db:
            new = self.start()[1]['payment_simulation']
            rows = db.execute('SELECT * FROM payment_simulations').fetchall()
            self.authority._db.execute('DELETE FROM payment_simulations')
            old = self.intent()
            self.assertEqual(db.execute('SELECT * FROM payment_simulations').fetchall(), rows)
        self.assertEqual((new['clientReference'], new['basis']), (old['clientReference'], old['basis']))
        posted = self.client.post(path(route='payment-simulation'), {}, self.bearer('A'))
        self.assertEqual(posted['status'], 202)
        self.now += 15
        status, body, _ = self.start()
        self.assertEqual((status, body['checkout_url'], body['payment_simulation']['paymentId']), (202, None, sim.PAYMENT))
        self.assertEqual(self.client.post(path(route='payment-simulation'), {}, self.bearer('B'))['status'], 403)

    def test_an_unpaid_share_recovers_from_a_failed_read_only_with_the_setting_on(self):
        self.start()
        off = TransportTestClient(self.make_app(origin=None))
        self.kaipay.answer = refuse(503, **{'Retry-After': '9'})
        self.assertEqual(self.status()[1]['payment_simulation']['state'], 'UNAVAILABLE')
        self.kaipay.answer = None  # KaiPay answers 404 now
        self.assertEqual(self.status(client=off)[1]['payment_simulation']['state'], 'UNAVAILABLE')
        status, body = self.status()
        shown = body['payment_simulation']
        self.assertEqual((status, shown['state'], shown['exists'], shown['retryAfter']), (200, 'NOT_SENT', True, None))
        self.assertEqual(self.rows(), [('B', None, None, 'NOT_SENT', None)])
        self.authority._db.execute("UPDATE payment_simulations SET outcome='UNAVAILABLE',payment_id=?", (sim.PAYMENT,))
        payment_checkout._store_row(self.authority, self.credentials['B'], 'meal', 'B', self.cfg, no_payment=True)
        self.assertEqual(self.rows(), [('B', sim.PAYMENT, None, 'UNAVAILABLE', None)])
        self.authority._db.execute('UPDATE payment_simulations SET payment_id=NULL')
        for outcome in ('REQUEST_UNKNOWN', 'REQUEST_UNKNOWN_CHECKED', 'UNAVAILABLE'):
            self.authority._db.execute('UPDATE payment_simulations SET outcome=?', (outcome,))
            self.assertEqual(self.status()[1]['payment_simulation']['state'], 'NOT_SENT', outcome)

    def test_a_link_also_brings_an_unpaid_share_back(self):
        self.intent()
        self.authority._db.execute("UPDATE payment_simulations SET outcome='UNAVAILABLE',retry_after=9")
        self.assertEqual(self.start()[1]['payment_simulation']['state'], 'NOT_SENT')
        self.assertEqual(self.rows(), [('B', None, None, 'NOT_SENT', None)])

    def test_a_known_payment_is_never_forgotten_and_gets_no_link(self):
        self.kaipay.pay(self.intent()['clientReference'], 'PROCESSING', 1)
        self.status()
        self.kaipay.payments.clear()  # as after a restored KaiPay database
        before = self.rows()
        self.assertEqual(self.status()[1]['payment_simulation']['state'], 'PENDING')
        status, body, _ = self.start()
        self.assertEqual((status, body['checkout_url'], body['payment_simulation']['state']), (202, None, 'PENDING'))
        self.assertEqual(self.rows(), before)

    def test_what_another_request_stores_during_the_call_wins_over_the_link(self):
        for columns, state in (("outcome='CONFLICT'", 'CONFLICT'),
                               (f"outcome='PENDING',payment_id='{sim.PAYMENT}',payment_version=1,payment_status='CREATED'", 'PENDING')):
            def store():
                with closing(sqlite3.connect(self.path, isolation_level=None)) as db:
                    db.execute('UPDATE payment_simulations SET ' + columns)
            self.kaipay.before = store
            with self.subTest(state=state):
                _, body, _ = self.start()
                self.assertEqual((body['checkout_url'], body['payment_simulation']['state']), (None, state))
                self.assertEqual(self.rows()[0][3], state)
            self.now += 15
            self.authority._db.execute('DELETE FROM payment_simulations')

    def test_no_other_table_changes_from_start_to_return(self):
        before = self.dump(without=('payment_simulations',))
        bill = self.client.get('/api/meals/meal/snapshot', self.bearer('A'))['body']
        reference = self.start()[1]['payment_simulation']['clientReference']
        self.kaipay.pay(reference)
        self.assertEqual(self.client.get('/?reference=' + reference)['status'], 200)
        self.assertEqual(self.status()[1]['payment_simulation']['state'], 'AUTHORIZED')
        self.assertEqual(self.dump(without=('payment_simulations',)), before)
        self.assertEqual(self.client.get('/api/meals/meal/snapshot', self.bearer('A'))['body'], bill)

    def test_the_link_is_in_no_table_log_error_or_repr(self):
        self.assertEqual(self.start()[1]['checkout_url'], LINK)
        self.now += 15
        self.kaipay.answer = lambda method, kind, reference, body: ok(checkout(reference, checkoutUrl=LINK + 'q'))
        errors = [self.start()]
        self.now += 15
        self.kaipay.answer = lambda method, kind, reference, body: ok(checkout(reference, simulation=False))
        errors.append(self.start())
        self.now += 15
        self.kaipay.answer = None
        self.kaipay.before = self.revoke
        errors.append(self.start())
        raw = b''.join(p.read_bytes() for p in Path(self.temp.name).iterdir() if p.is_file())
        self.assertNotIn(TOKEN[:20].encode(), raw)
        text = repr(self.dump()) + repr(self.log) + repr(errors) + repr(vars(self.app)) + repr(vars(self.app.simulation_client))
        self.assertNotIn(TOKEN[:20], text)
        self.assertNotIn(self.cfg.credential, repr(self.dump()) + repr(self.log) + repr(errors))
        self.assertGreaterEqual(len(self.log), 5)

    def test_failures_while_storing_can_be_repeated(self):
        authority = self.app.get_authority()
        for stage, code, stored in (('checkout_before_commit', 'storage_error', 0), ('checkout_after_commit', 'commit_uncertain', 1)):
            def fail(at):
                if at == stage:
                    raise RuntimeError()
            authority._failure_hook = fail
            with self.subTest(stage=stage):
                self.assertEqual(self.start()[1]['error'], code)
                self.assertEqual((len(self.rows()), self.kaipay.calls, self.limit_is_unused()), (stored, [], True))
        authority._failure_hook = None
        with closing(sqlite3.connect(self.path, isolation_level=None)) as lock:
            lock.execute('BEGIN IMMEDIATE')
            self.assertEqual(self.start()[1]['error'], 'busy')
            lock.execute('ROLLBACK')
        self.authority._db.execute("UPDATE payment_simulations SET basis=x'7b7d'")
        self.assertEqual(self.start()[1]['error'], 'simulation_conflict')
        self.authority._db.execute('DELETE FROM payment_simulations')
        self.assertEqual(self.start()[0], 200)


class CallbackAndErasureTests(CheckoutCase):
    def test_a_callback_for_such_a_payment_is_shown_as_today(self):
        self.finalize()
        app = self.make_app(webhook_config=events.webhook_config())
        client = TransportTestClient(app)
        started = self.start(client=client)[1]['payment_simulation']
        self.assertEqual((started['state'], started['source']), ('NOT_SENT', None))
        body = json.dumps(events.event()).encode()
        headers = {'CONTENT_TYPE': 'application/json', 'HTTP_WEBHOOK_ID': json.loads(body)['id'],
                   'HTTP_WEBHOOK_SIGNATURE': events.sign(body, t=self.now)}
        self.assertEqual(client.post(events.EVENTS_PATH, body, headers)['status'], 200)
        # Matched by payment ID, which only a status read finds.
        self.assertEqual(self.status(client=client)[1]['payment_simulation']['source'], None)
        self.kaipay.pay(started['clientReference'], 'PROCESSING', 1)
        shown = self.status(client=client)[1]['payment_simulation']
        self.assertEqual((shown['state'], shown['source']), ('AUTHORIZED', 'callback'))
        self.now += 15
        status, body, _ = self.start(client=client)
        self.assertEqual((status, body['checkout_url'], body['payment_simulation']['source']), (200, None, 'callback'))

    def test_delete_meal_still_removes_everything(self):
        self.finalize()
        self.start()
        self.assertEqual(len(self.rows()), 1)
        self.app.close()
        self.authority.close()

        def delete(*confirm):
            out, err = io.StringIO(), io.StringIO()
            code = admin.main(['delete-meal', '--db', str(self.path), '--meal', 'meal', *confirm], out=out, err=err)
            self.assertEqual((code, err.getvalue()), (0, ''), out.getvalue())
            return out.getvalue()
        planned = delete()
        self.assertIn('payment_simulations: 1', planned)
        delete('--confirm', re.search(r'--confirm ([0-9a-f]{8})', planned)[1])
        left = self.dump()
        self.assertEqual((left['payment_simulations'], left['meals'], left['participants']), ([], [], []))


if __name__ == '__main__':
    unittest.main()
