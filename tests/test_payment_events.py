"""KaiPay's signed simulated-payment callbacks: evidence only, off by default."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import hmac
import http.client
from io import BytesIO
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import traceback
import unittest
from unittest.mock import patch
import uuid
from wsgiref.simple_server import WSGIRequestHandler, make_server

from settletable import payment_events, wsgi
from settletable.authority import Authority, AuthorityError, Participant
from settletable.payment_events import EVENTS_PATH, WebhookConfig
from settletable.transport import SettleTableApp
import test_payment_simulation as sim
from test_transport import TransportTestClient

# The published example in KaiPay's docs/webhooks.md; test data, not a real secret.
SECRET_TEXT = 'AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8'
SECRET = bytes(range(32))
KID = '11111111-2222-4333-8444-555555555555'
MERCHANT = '99999999-8888-4777-8666-555555555555'
T = 1798000000
VECTOR = (b'{"id":"aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee","type":"payment.authorized","version":1,'
          b'"occurred_at":"2026-12-23T00:00:00Z","merchant_id":"99999999-8888-4777-8666-555555555555",'
          b'"data":{"payment_id":"12345678-1234-4234-8234-123456789abc","amount_cents":863,"currency":"MYR",'
          b'"status":"AUTHORIZED"}}')
VECTOR_MAC = 'd946af1342f2adf2ba3a682557dd38e0767892f3b8241c9700a95878bfe240fd'
TEST_VECTOR = (b'{"id":"bbbbbbbb-cccc-4ddd-8eee-ffffffffffff","type":"webhook.test","version":1,'
               b'"occurred_at":"2026-12-23T00:00:00Z","merchant_id":"99999999-8888-4777-8666-555555555555",'
               b'"data":{"challenge":"00112233445566778899aabbccddeeff"}}')
TEST_MAC = 'b4606b1447f583659ca9e4180fd232e3c84e5b7496d0afd04853c42084119777'
TEST_PROOF = 'v1=a7d8eaa63b5e1c40753ed7d837199ccbf3003737510a305167cadabc9c1fa706'
OTHER_KID = '22222222-3333-4444-8555-666666666666'
OTHER_SECRET_TEXT = 'ICEiIyQlJicoKSorLC0uLzAxMjM0NTY3ODk6Ozw9Pj8'
OTHER_SECRET = bytes(range(32, 64))
STATUS = {'payment.authorized': 'AUTHORIZED', 'payment.declined': 'DECLINED', 'payment.failed': 'FAILED',
          'payment.captured': 'CAPTURED'}
SIMULATION = '/api/meals/meal/participants/B/payment-simulation'
SIMULATION_ENV = {'SETTLETABLE_KAIPAY_ENABLED': '1', 'SETTLETABLE_KAIPAY_BASE_URL': 'http://127.0.0.1:1',
                  'SETTLETABLE_KAIPAY_INTEGRATION_ID': sim.INTEGRATION, 'SETTLETABLE_KAIPAY_NAMESPACE': sim.NAMESPACE,
                  'SETTLETABLE_KAIPAY_CREDENTIAL': 'kp_int_fixture.' + 'A' * 43}


def webhook_config(keys=f'{KID}:{SECRET_TEXT}'):
    return WebhookConfig(MERCHANT, keys)


def sign(body, t=T, kid=KID, secret=SECRET):
    mac = hmac.new(secret, f'v1\n{kid}\n{t}\n'.encode() + body, hashlib.sha256).hexdigest()
    return f't={t},kid={kid},v1={mac}'


def event(kind='payment.authorized', *, data=None, **changes):
    body = {'id': str(uuid.uuid4()), 'type': kind, 'version': 1, 'occurred_at': '2026-12-23T00:00:00.123456789Z',
            'merchant_id': MERCHANT, 'data': {'payment_id': sim.PAYMENT, 'amount_cents': 1234, 'currency': 'MYR',
                                              'status': STATUS.get(kind, 'OTHER')}}
    body['data'].update(data or {})
    body.update(changes)
    return body


def refund():
    body = event('refund.completed')
    body['data'] = {'refund_id': str(uuid.uuid4()), 'payment_id': sim.PAYMENT, 'refund_amount_cents': 200,
                    'currency': 'MYR', 'status': 'COMPLETED', 'payment_status': 'PARTIALLY_REFUNDED'}
    return body


class EventCase(unittest.TestCase):
    finalize = sim.SimulationTests.finalize
    intent = sim.SimulationTests.intent
    remote = sim.SimulationTests.remote
    observe = sim.SimulationTests.observe

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'events.sqlite'
        self.now = T
        self.authority = Authority(self.path, clock=lambda: self.now)
        self.addCleanup(lambda: self.authority.close())
        grants = self.authority.bootstrap('meal', (Participant('A', 'Organizer', True), Participant('B', 'Diner'),
                                                   Participant('C', 'Managed')))
        self.credentials = {s.participant_id: s.credential for s in grants.sessions}
        self.cfg = sim.config()
        self.kaipay = sim.RecordingClient()
        self.log = []
        self.app = self.make_app()
        self.client = TransportTestClient(self.app)

    def make_app(self, webhook=None):
        app = SettleTableApp(self.path, clock=lambda: self.now, simulation_config=self.cfg, simulation_client=self.kaipay,
                             webhook_config=webhook or webhook_config(), logger=self.log.append)
        self.addCleanup(app.close)
        return app

    def send(self, body, signature=None, headers=None, client=None, **signing):
        """Send like KaiPay does: no action header, origin or cookie."""
        raw = body if isinstance(body, bytes) else json.dumps(body, separators=(',', ':')).encode()
        try:
            event_id = json.loads(raw)['id']
        except (ValueError, KeyError, TypeError, RecursionError):
            event_id = str(uuid.uuid4())
        environ = {'CONTENT_TYPE': 'application/json; charset=UTF-8', 'HTTP_WEBHOOK_ID': event_id,
                   'HTTP_WEBHOOK_DELIVERY_ID': str(uuid.uuid4()), 'HTTP_X_SETTLETABLE_ACTION': '', 'HTTP_ORIGIN': '',
                   'HTTP_WEBHOOK_SIGNATURE': signature if signature is not None else sign(raw, **signing)}
        environ.update(headers or {})
        return (client or self.client).request('POST', EVENTS_PATH, raw, environ)

    def rows(self):
        return self.authority._db.execute('SELECT * FROM payment_simulation_events ORDER BY event_id').fetchall()

    def dump(self):
        tables = [t for (t,) in self.authority._db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall()]
        return {t: sorted(map(repr, self.authority._db.execute(f'SELECT * FROM "{t}"'))) for t in tables
                if t != 'payment_simulation_events'}

    def pending(self, version=1):
        """A finalized meal whose simulation was accepted but not answered yet."""
        self.finalize()
        reference = self.intent()['clientReference']
        self.observe(self.remote(reference, version, 'PROCESSING'))
        return reference

    def shown(self, who='A', client=None):
        result = (client or self.client).get(SIMULATION, {'HTTP_AUTHORIZATION': 'Bearer ' + self.credentials[who]})
        value = json.loads(result['body'])['payment_simulation']
        return value['state'], value.get('source', 'absent')


class ConfigurationTests(unittest.TestCase):
    def load(self, **env):
        with patch.dict(os.environ, env, clear=True):
            return WebhookConfig.from_env()

    def test_off_by_default_and_partly_set_or_malformed_fails(self):
        prefix = 'SETTLETABLE_KAIPAY_WEBHOOK_'
        key = f'{KID}:{SECRET_TEXT}'
        other = f'{OTHER_KID}:{OTHER_SECRET_TEXT}'
        self.assertIsNone(self.load())
        self.assertEqual(self.load(**{prefix + 'MERCHANT_ID': MERCHANT, prefix + 'KEYS': key}).secrets, {KID: SECRET})
        self.assertEqual(self.load(**{prefix + 'MERCHANT_ID': MERCHANT, prefix + 'KEYS': f'{key},{other}'}).secrets,
                         {KID: SECRET, OTHER_KID: OTHER_SECRET})
        broken = [{'MERCHANT_ID': MERCHANT}, {'KEYS': key}, {'MERCHANT_ID': '', 'KEYS': ''}]
        broken += [{'MERCHANT_ID': merchant, 'KEYS': key} for merchant in ('', 'x', MERCHANT.upper().replace('9', 'A'),
                                                                            ' ' + MERCHANT)]
        broken += [{'MERCHANT_ID': MERCHANT, 'KEYS': keys} for keys in (
            '', KID, SECRET_TEXT, f'{key},', f'{key}, {other}', f'{key},{key}', f'{key},{other},{MERCHANT}:{SECRET_TEXT}',
            f'{key}=', f'{key}:x', f'{KID}:{SECRET_TEXT[:-1]}', f'{KID}:{SECRET_TEXT[:-1]}9', f'{KID}:{SECRET_TEXT[:-1]}+',
            f'AAAAAAAA{key[8:]}', f'{key}\n')]
        for case in broken:
            with self.subTest(case=case), self.assertRaises(ValueError) as caught:
                self.load(**{prefix + name: value for name, value in case.items()})
            self.assertEqual(str(caught.exception), 'invalid_webhook_configuration')
            self.assertNotIn(SECRET_TEXT[:-1], ''.join(traceback.format_exception(caught.exception)))

    def test_startup_fails_without_the_simulation(self):
        env = {'SETTLETABLE_KAIPAY_WEBHOOK_MERCHANT_ID': MERCHANT,
               'SETTLETABLE_KAIPAY_WEBHOOK_KEYS': f'{KID}:{SECRET_TEXT}'}
        for enabled in ({}, {'SETTLETABLE_KAIPAY_ENABLED': '0'}):
            with patch.dict(os.environ, {**env, **enabled}, clear=True), \
                    self.assertRaisesRegex(ValueError, '^invalid_webhook_configuration$'):
                SettleTableApp('unused.sqlite')
        with patch.dict(os.environ, {**env, **SIMULATION_ENV}, clear=True):
            self.assertEqual(SettleTableApp('unused.sqlite').webhook_config.merchant_id, MERCHANT)
        with patch.dict(os.environ, SIMULATION_ENV, clear=True):
            self.assertIsNone(SettleTableApp('unused.sqlite').webhook_config)

    def test_no_secret_in_repr(self):
        shown = repr(webhook_config())
        self.assertIn(MERCHANT, shown)
        for secret in (SECRET_TEXT, repr(SECRET)):
            self.assertNotIn(secret, shown)


class RouteTests(EventCase):
    def assertRefused(self, status, result, error=None):
        self.assertEqual(result['status'], status, result['body'])
        if error:
            self.assertEqual(json.loads(result['body'])['error'], error)
        self.assertEqual(self.rows(), [])

    def test_published_vector_is_accepted_and_stored_without_its_body(self):
        result = self.send(VECTOR, f't={T},kid={KID},v1={VECTOR_MAC}')
        self.assertEqual((result['status'], json.loads(result['body'])), (200, {'ok': True}))
        self.assertEqual(self.rows(), [(MERCHANT, 'aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee', 'payment.authorized',
            '12345678-1234-4234-8234-123456789abc', 'AUTHORIZED', 863, 'MYR', '2026-12-23T00:00:00Z', T,
            hashlib.sha256(VECTOR).hexdigest())])

    def test_published_test_event_gets_the_proof_and_stores_nothing(self):
        result = self.send(TEST_VECTOR, f't={T},kid={KID},v1={TEST_MAC}')
        self.assertEqual(result['status'], 200)
        self.assertEqual(result['headers']['Webhook-Test-Proof'], TEST_PROOF)
        self.assertEqual(self.rows(), [])
        refused = self.send(TEST_VECTOR, f't={T},kid={KID},v1={VECTOR_MAC}')
        self.assertRefused(401, refused)
        self.assertNotIn('Webhook-Test-Proof', refused['headers'])
        for challenge in (None, 'A' * 32, '0' * 31, '0' * 33, '0' * 32 + '\n', 1):
            body = event('webhook.test')
            body['data'] = {'challenge': challenge}
            with self.subTest(challenge=challenge):
                self.assertRefused(400, self.send(body), 'invalid_event')

    def test_changed_body_key_time_secret_or_header_is_refused(self):
        good = f't={T},kid={KID},v1={VECTOR_MAC}'
        self.assertRefused(401, self.send(VECTOR.replace(b'863', b'864'), good), 'invalid_signature')
        self.assertRefused(401, self.send(VECTOR + b'\n', good))
        self.assertRefused(401, self.send(VECTOR, secret=OTHER_SECRET))
        for header in ('', good.replace(KID, OTHER_KID), good.replace(str(T), str(T + 1)), good + ',' + good, good + ', ' + good,
                       good + ',v1=' + VECTOR_MAC, good.upper(), good.replace(VECTOR_MAC, VECTOR_MAC.upper()), ' ' + good,
                       good + '\n', good.replace(',', ', '), good.replace('v1=', 'v2='), good[:-1], good + '0',
                       f'kid={KID},t={T},v1={VECTOR_MAC}', f't=+{T},kid={KID},v1={VECTOR_MAC}',
                       f't={"9" * 400},kid={KID},v1={VECTOR_MAC}', good.replace('1798', '\u0661798')):
            with self.subTest(header=header):
                self.assertRefused(401, self.send(VECTOR, header), 'invalid_signature')
        self.assertEqual(self.send(VECTOR, good)['status'], 200)

    def test_nothing_is_parsed_or_opened_before_the_signature_is_checked(self):
        path = Path(self.temp.name) / 'untouched.sqlite'
        app = SettleTableApp(path, clock=lambda: self.now, simulation_config=self.cfg, simulation_client=self.kaipay,
                             webhook_config=webhook_config())
        self.addCleanup(app.close)
        client = TransportTestClient(app)
        for raw in (b'{', VECTOR):
            with self.subTest(raw=raw):
                self.assertRefused(401, self.send(raw, 'junk', client=client), 'invalid_signature')
                self.assertRefused(401, self.send(raw, t=T - 301, client=client), 'invalid_signature')
        self.assertFalse(path.exists())
        self.assertEqual(self.send(VECTOR, client=client)['status'], 200)
        self.assertTrue(path.exists())

    def test_time_window_is_300_seconds_both_ways(self):
        for t, status in ((T - 301, 401), (T + 301, 401), (T - 300, 200), (T + 300, 200)):
            with self.subTest(t=t):
                self.assertEqual(self.send(event(), t=t)['status'], status)
        self.assertEqual(len(self.rows()), 2)

    def test_signed_but_malformed_events_are_refused(self):
        def without(body, name):
            return {k: v for k, v in body.items() if k != name}
        bad = [event(merchant_id=str(uuid.uuid4())), event(version=2), event(version='1'), event(version=True),
               event(id='x'), event(type=''), event(type=1), event(type='Payment.authorized'), event(type='a' * 65),
               event(occurred_at='2026-12-23T00:00:00'), event(occurred_at='2026-13-23T00:00:00Z'), event(occurred_at=1),
               event(data={'payment_id': None}), event(data={'payment_id': 'x'}), event(data={'payment_id': sim.PAYMENT.upper()}),
               event(data={'amount_cents': '1234'}), event(data={'amount_cents': True}), event(data={'amount_cents': -1}),
               event(data={'amount_cents': 2 ** 63}), event(data={'currency': 'myr'}), event(data={'status': 'DECLINED'}),
               event(data={'status': None}), {**event(), 'data': []}, [], 'text', None,
               *(without(event(), name) for name in ('type', 'version', 'occurred_at', 'merchant_id', 'data'))]
        for body in bad:
            with self.subTest(body=body):
                self.assertRefused(400, self.send(body))
        good = json.dumps(event()).encode()
        for raw in (b'', b'{', b'\xff', good.replace(b'1234', b'1234.0'), good.replace(b'1234', b'NaN'),
                    good.replace(b'"version": 1', b'"version": 1, "version": 1'),
                    good.replace(b'"currency"', b'"status": "DECLINED", "currency"'),
                    good.replace(b'1234', b'9' * 30), b'[' * 4000):
            with self.subTest(raw=raw[:40]):
                self.assertRefused(400, self.send(raw))

    def test_webhook_id_must_be_the_id_in_the_body(self):
        body = event()
        for value in (str(uuid.uuid4()), '', body['id'].upper(), f'{body["id"]},{body["id"]}'):
            with self.subTest(value=value):
                self.assertRefused(400, self.send(body, headers={'HTTP_WEBHOOK_ID': value}), 'invalid_event')

    def test_size_length_type_and_method(self):
        body = json.dumps(event()).encode()
        self.assertEqual(self.send(body + b' ' * (4096 - len(body)))['status'], 200)
        self.authority._db.execute('DELETE FROM payment_simulation_events')
        self.assertRefused(413, self.send(body + b' ' * (4097 - len(body))))
        self.assertRefused(411, self.send(body, headers={'CONTENT_LENGTH': ''}))
        for length in ('-1', '+5', ' 5', '1_0', '0x5', '\u0665', str(len(body) + 1)):
            with self.subTest(length=length):
                self.assertRefused(400, self.send(body, headers={'CONTENT_LENGTH': length}))
        self.assertRefused(400, self.send(body, headers={'HTTP_TRANSFER_ENCODING': 'chunked', 'CONTENT_LENGTH': str(len(body))}))
        for kind in ('', 'text/plain', 'application/jsonx', 'application/json; charset=latin-1',
                     'application/json; charset=utf-8; x=1', 'application/json, application/json'):
            with self.subTest(kind=kind):
                self.assertRefused(400, self.send(body, headers={'CONTENT_TYPE': kind}))
        for method in ('GET', 'HEAD', 'PUT', 'DELETE', 'OPTIONS'):
            with self.subTest(method=method):
                self.assertRefused(404, self.client.request(method, EVENTS_PATH))
        for kind in ('application/json', 'Application/JSON;charset="UTF-8"', 'application/json ; charset=utf-8'):
            with self.subTest(kind=kind):
                self.assertEqual(self.send(event(), headers={'CONTENT_TYPE': kind})['status'], 200)

    def test_host_check_and_header_limits_come_first(self):
        client = TransportTestClient(self.app, host='attacker.invalid')
        self.assertRefused(400, self.send(event(), client=client), 'invalid_host')
        self.assertRefused(431, self.send(event(), headers={'HTTP_X_LONG': 'x' * 5000}))

    def test_cookies_and_bearer_change_nothing(self):
        for headers in ({'HTTP_COOKIE': 'settletable_session=' + self.credentials['A']},
                        {'HTTP_AUTHORIZATION': 'Bearer ' + self.credentials['B']},
                        {'HTTP_COOKIE': 'settletable_session=x', 'HTTP_AUTHORIZATION': 'Bearer y'},
                        {'HTTP_ORIGIN': 'http://attacker.invalid'}):
            with self.subTest(headers=headers):
                self.assertEqual(self.send(event(), headers=headers)['status'], 200)
                self.assertEqual(self.send(event(), 'bad', headers=headers)['status'], 401)
        # Nothing on the route looks at them, not even to parse them.
        class Watched(dict):
            read = set()
            def get(self, key, default=None):
                self.read.add(key)
                return super().get(key, default)
            def __getitem__(self, key):
                self.read.add(key)
                return super().__getitem__(key)
        self.app._dispatch(watched := Watched(REQUEST_METHOD='POST', PATH_INFO=EVENTS_PATH, HTTP_HOST='localhost:8000',
            HTTP_COOKIE='a=b', HTTP_AUTHORIZATION='Bearer x', CONTENT_LENGTH=str(len(TEST_VECTOR)),
            CONTENT_TYPE='application/json', HTTP_WEBHOOK_ID='bbbbbbbb-cccc-4ddd-8eee-ffffffffffff',
            HTTP_WEBHOOK_SIGNATURE=f't={T},kid={KID},v1={TEST_MAC}', **{'wsgi.input': BytesIO(TEST_VECTOR)}))
        self.assertFalse(watched.read & {'HTTP_COOKIE', 'HTTP_AUTHORIZATION', 'HTTP_ORIGIN', 'HTTP_X_SETTLETABLE_ACTION'})

    def test_other_post_routes_keep_their_checks(self):
        body = json.dumps(event()).encode()
        signed = {'HTTP_WEBHOOK_SIGNATURE': sign(body), 'HTTP_COOKIE': 'settletable_session=' + self.credentials['A']}
        for path in (SIMULATION, EVENTS_PATH + '/x', EVENTS_PATH + 'x', '/api/meals/meal/apply'):
            with self.subTest(path=path):
                missing = self.client.request('POST', path, body, {**signed, 'HTTP_X_SETTLETABLE_ACTION': ''})
                self.assertEqual(json.loads(missing['body'])['error'], 'missing_action_header')
                foreign = self.client.request('POST', path, body, {**signed, 'HTTP_ORIGIN': 'http://attacker.invalid'})
                self.assertEqual(json.loads(foreign['body'])['error'], 'origin_mismatch')

    def test_not_configured_is_404_and_reads_nothing(self):
        app = SettleTableApp(self.path, clock=lambda: self.now, simulation_config=self.cfg, simulation_client=self.kaipay)
        self.addCleanup(app.close)
        self.assertIsNone(app.webhook_config)
        self.assertRefused(404, self.send(event(), client=TransportTestClient(app)), 'not_found')
        self.assertRefused(404, self.send(b'junk', 'junk', client=TransportTestClient(app)), 'not_found')

    def test_two_keys_during_a_rotation(self):
        both = TransportTestClient(self.make_app(webhook_config(f'{OTHER_KID}:{OTHER_SECRET_TEXT},{KID}:{SECRET_TEXT}')))
        self.assertEqual(self.send(event(), client=both)['status'], 200)
        self.assertEqual(self.send(event(), client=both, kid=OTHER_KID, secret=OTHER_SECRET)['status'], 200)
        self.assertEqual(self.send(event(), client=both, kid=OTHER_KID, secret=SECRET)['status'], 401)
        self.assertEqual(self.send(event(), kid=OTHER_KID, secret=OTHER_SECRET)['status'], 401)
        proof = self.send(TEST_VECTOR, client=both, kid=OTHER_KID, secret=OTHER_SECRET)['headers']['Webhook-Test-Proof']
        self.assertEqual(proof, 'v1=' + hmac.new(OTHER_SECRET, f'test-v1\n{OTHER_KID}\n'.encode()
                                                 + b'00112233445566778899aabbccddeeff', hashlib.sha256).hexdigest())

    def test_no_secret_or_signature_in_logs_or_answers(self):
        answers = [self.send(VECTOR), self.send(VECTOR, 'bad'), self.send(event(version=2)), self.send(TEST_VECTOR)]
        text = repr(answers) + repr(self.log)
        self.assertEqual(len(self.log), 4)
        for secret in (SECRET_TEXT, SECRET.hex(), VECTOR_MAC):
            self.assertNotIn(secret, text)


class StorageTests(EventCase):
    def test_same_event_again_changes_nothing_and_other_bytes_conflict(self):
        body = event()
        self.assertEqual(self.send(body)['status'], 200)
        stored = self.rows()
        self.now += 60
        self.assertEqual(self.send(body, t=self.now)['status'], 200)
        changed = self.send({**body, 'occurred_at': '2026-12-23T00:00:01Z'}, t=self.now)
        self.assertEqual((changed['status'], json.loads(changed['body'])['error']), (409, 'event_conflict'))
        spaced = self.send(json.dumps(body).encode(), t=self.now)  # same meaning, other bytes
        self.assertEqual(spaced['status'], 409)
        self.assertEqual(self.rows(), stored)

    def test_events_are_deduplicated_per_merchant(self):
        other = str(uuid.uuid4())
        client = TransportTestClient(self.make_app(WebhookConfig(other, f'{KID}:{SECRET_TEXT}')))
        body = event()
        self.assertEqual(self.send(body)['status'], 200)
        self.assertEqual(self.send({**body, 'merchant_id': other}, client=client)['status'], 200)
        self.assertEqual({row[0] for row in self.rows()}, {MERCHANT, other})

    def test_same_event_at_the_same_time_gives_one_row(self):
        body, workers = event(), 4
        barrier = threading.Barrier(workers)

        def deliver(_):
            self.app.get_authority()
            barrier.wait(timeout=10)
            try:
                return self.send(body)['status']
            finally:
                self.app.close()
        with ThreadPoolExecutor(max_workers=workers) as pool:
            self.assertEqual(list(pool.map(deliver, range(workers))), [200] * workers)
        self.assertEqual(len(self.rows()), 1)

    def test_answer_comes_after_the_commit_and_failures_can_be_retried(self):
        body = event()
        with closing(sqlite3.connect(self.path, isolation_level=None)) as lock:
            lock.execute('BEGIN IMMEDIATE')
            busy = self.send(body)
            self.assertEqual((busy['status'], json.loads(busy['body'])['error']), (503, 'busy'))
            lock.execute('ROLLBACK')
        authority = self.app.get_authority()
        for stage, status, stored in (('payment_event_before_commit', 500, 0), ('payment_event_after_commit', 503, 1)):
            def fail(at):
                if at == stage:
                    raise RuntimeError()
            authority._failure_hook = fail
            with self.subTest(stage=stage):
                self.assertEqual(self.send(body)['status'], status)
                self.assertEqual(len(self.rows()), stored)
        authority._failure_hook = None
        self.assertEqual(self.send(body)['status'], 200)
        self.assertEqual(len(self.rows()), 1)

    def test_unknown_types_and_payments_are_stored(self):
        unknown = event('payment.expired', data={'payment_id': 7, 'amount_cents': 2 ** 63 - 1, 'status': 'x y', 'currency': 5})
        elsewhere = event(data={'payment_id': str(uuid.uuid4())})
        for body in (unknown, elsewhere, refund(), event('payment.captured'), {**event('a.b'), 'data': {}}):
            with self.subTest(body=body):
                self.assertEqual(self.send(body)['status'], 200)
        stored = {row[1]: row[2:7] for row in self.rows()}
        self.assertEqual(stored[unknown['id']], ('payment.expired', None, None, 2 ** 63 - 1, None))
        self.assertIn(('refund.completed', sim.PAYMENT, 'COMPLETED', 200, 'MYR'), stored.values())
        self.assertEqual(len(stored), 5)

    def test_only_old_unmatched_events_are_removed(self):
        self.pending()
        self.intent('C')  # a simulation without a payment ID must not keep unmatched events alive
        matched, unmatched, nameless = event(), event(data={'payment_id': str(uuid.uuid4())}), {**event('a.b'), 'data': {}}
        for body in (matched, unmatched, nameless):
            self.send(body)
        self.now += 30 * 86400
        self.send(event(id='00000000-0000-4000-8000-000000000001'), t=self.now)
        self.assertEqual(len(self.rows()), 4)  # exactly 30 days is not older than 30 days
        self.now += 1
        self.send(event(id='00000000-0000-4000-8000-000000000001'), t=self.now)
        self.assertEqual(len(self.rows()), 4)  # a duplicate (here a refused one) removes nothing
        self.send(event(id='00000000-0000-4000-8000-000000000002'), t=self.now)
        self.assertEqual({row[1] for row in self.rows()}, {matched['id'], '00000000-0000-4000-8000-000000000001',
                                                           '00000000-0000-4000-8000-000000000002'})

    def test_startup_removes_old_unmatched_events_and_never_blocks(self):
        for body in (event(), event(data={'payment_id': str(uuid.uuid4())})):
            self.send(body)
        self.pending()
        self.authority._db.execute('UPDATE payment_simulation_events SET received_at=1')
        with self.assertLogs('settletable.wsgi', 'WARNING') as logs:
            wsgi.sweep_payment_events(str(self.path), None)
        self.assertIn('Removed 1 old unmatched', logs.output[0])
        self.assertEqual([row[3] for row in self.rows()], [sim.PAYMENT])
        with closing(sqlite3.connect(self.path, isolation_level=None)) as lock:
            lock.execute('BEGIN IMMEDIATE')
            with self.assertLogs('settletable.wsgi', 'WARNING'):
                wsgi.sweep_payment_events(str(self.path), None)
            lock.execute('ROLLBACK')
        missing = Path(self.temp.name) / 'missing.sqlite'
        wsgi.sweep_payment_events(str(missing), None)
        self.assertFalse(missing.exists())

    def test_startup_runs_the_sweep(self):
        env = {**SIMULATION_ENV, 'SETTLETABLE_DB_PATH': str(self.path), 'SETTLETABLE_KAIPAY_WEBHOOK_MERCHANT_ID': MERCHANT,
               'SETTLETABLE_KAIPAY_WEBHOOK_KEYS': f'{KID}:{SECRET_TEXT}'}
        self.send(event())
        self.authority._db.execute('UPDATE payment_simulation_events SET received_at=1')
        with patch.dict(os.environ, env, clear=True):
            app = wsgi.create_app()
        app.close()
        self.assertEqual(app.webhook_config.merchant_id, MERCHANT)
        self.assertEqual(self.rows(), [])

    def test_an_older_database_only_gains_the_table(self):
        self.pending()
        self.authority._db.execute('DROP TABLE payment_simulation_events')
        before = self.dump()
        self.authority.close()
        self.authority = Authority(self.path, clock=lambda: self.now)
        self.assertEqual((self.dump(), self.rows()), (before, []))


class DisplayTests(EventCase):
    def test_results_are_shown_while_the_poll_is_pending(self):
        self.pending()
        self.assertEqual(self.shown(), ('PENDING', None))
        for kind, state in payment_events.RESULTS.items():
            with self.subTest(kind=kind):
                self.assertEqual(self.send(event(kind))['status'], 200)
                self.assertEqual(self.shown(), (state, 'callback'))
                self.assertEqual(self.shown('B'), (state, 'callback'))
                self.authority._db.execute('DELETE FROM payment_simulation_events')
        denied = self.client.get(SIMULATION.replace('/B/', '/A/'), {'HTTP_AUTHORIZATION': 'Bearer ' + self.credentials['B']})
        self.assertEqual(denied['status'], 403)
        self.assertEqual(self.client.get(SIMULATION)['status'], 401)

    def test_accepted_event_changes_no_other_table(self):
        self.pending()
        before = self.dump()
        for body in (event(), refund(), event('payment.captured'), event('payment.declined'), event(data={'amount_cents': 1})):
            self.assertEqual(self.send(body)['status'], 200)
            self.assertEqual(self.dump(), before)
        self.assertEqual(len(self.rows()), 5)
        snapshot = self.authority.snapshot(self.credentials['A'], 'meal')
        self.assertEqual(snapshot.funding.total_contributed_sen, 0)

    def test_event_before_the_payment_is_known_counts_once_it_is(self):
        self.finalize()
        reference = self.intent()['clientReference']
        self.observe_outcome('REQUEST_UNKNOWN')
        self.assertEqual(self.send(event())['status'], 200)
        self.assertEqual(self.shown(), ('REQUEST_UNKNOWN', None))
        self.kaipay.outcome = {'remote': self.remote(reference, 0, 'CREATED')}  # the existing refresh finds the ID
        self.assertEqual(self.shown(), ('AUTHORIZED', 'callback'))

    def observe_outcome(self, outcome):
        self.authority.observe_payment_simulation(self.credentials['A'], 'meal', 'B', self.cfg, {'outcome': outcome})

    def test_stale_and_agreeing_polls_after_the_event(self):
        reference = self.pending(version=3)
        self.send(event())
        for version, status, shown in ((1, 'CREATED', ('AUTHORIZED', 'callback')), (4, 'PROCESSING', ('AUTHORIZED', 'callback')),
                                       (5, 'AUTHORIZED', ('AUTHORIZED', 'poll'))):
            with self.subTest(version=version):
                self.kaipay.outcome = {'remote': self.remote(reference, version, status)}
                self.assertEqual(self.shown(), shown)
        self.kaipay.outcome = {'outcome': 'UNAVAILABLE'}
        self.assertEqual(self.shown(), ('AUTHORIZED', 'poll'))

    def test_result_stays_when_kaipay_is_offline(self):
        self.pending()
        self.send(event('payment.declined'))
        self.kaipay.outcome = {'outcome': 'UNAVAILABLE'}
        self.assertEqual(self.shown(), ('DECLINED', 'callback'))

    def test_disagreement_is_a_conflict(self):
        reference = self.pending()
        self.send(event('payment.declined'))
        self.kaipay.outcome = {'remote': self.remote(reference, 2, 'AUTHORIZED')}
        self.assertEqual(self.shown(), ('CONFLICT', None))
        polled = self.authority._db.execute('SELECT payment_status,outcome FROM payment_simulations').fetchall()
        self.assertEqual(polled, [('AUTHORIZED', 'AUTHORIZED')])  # the polled row keeps what the poll said

    def test_two_different_results_are_a_conflict(self):
        self.pending()
        self.send(event())
        self.send(event('payment.failed'))
        self.assertEqual(self.shown(), ('CONFLICT', None))

    def test_other_amount_or_currency_is_a_conflict_whatever_the_poll_says(self):
        reference = self.pending()
        for data in ({'amount_cents': 1233}, {'currency': 'USD'}):
            for version, status in ((2, 'PROCESSING'), (3, 'AUTHORIZED'), (4, 'CAPTURED')):
                self.authority._db.execute('DELETE FROM payment_simulation_events')
                self.authority._db.execute("UPDATE payment_simulations SET payment_version=1,payment_status='CREATED',outcome='PENDING'")
                self.send(event(data=data))
                self.kaipay.outcome = {'remote': self.remote(reference, version, status)}
                with self.subTest(data=data, status=status):
                    self.assertEqual(self.shown(), ('CONFLICT', None))

    def test_one_event_that_fits_does_not_excuse_one_that_does_not(self):
        self.pending()
        self.send(event())
        self.send(event(data={'amount_cents': 1}))
        self.assertEqual(self.shown(), ('CONFLICT', None))

    def test_an_unsupported_polled_status_is_not_hidden(self):
        reference = self.pending()
        self.send(event())
        self.kaipay.outcome = {'remote': self.remote(reference, 2, 'CAPTURED')}
        self.assertEqual(self.shown(), ('UNEXPECTED_STATUS', None))

    def test_order_does_not_matter_and_captures_and_refunds_never_show(self):
        self.pending()
        for bodies in ((event('payment.captured'), event(), refund()), (refund(), event(), event('payment.captured'))):
            self.authority._db.execute('DELETE FROM payment_simulation_events')
            shown = []
            for body in bodies:
                self.assertEqual(self.send(body)['status'], 200)
                shown.append(self.shown())
            self.assertEqual(shown, [('PENDING', None)] + [('AUTHORIZED', 'callback')] * 2)

    def test_events_of_another_merchant_or_payment_are_ignored(self):
        self.pending()
        self.send(event(data={'payment_id': str(uuid.uuid4())}))
        self.send(event())
        self.authority._db.execute('UPDATE payment_simulation_events SET merchant_id=? WHERE payment_id=?',
                                   (str(uuid.uuid4()), sim.PAYMENT))
        self.assertEqual(self.shown(), ('PENDING', None))

    def test_polling_is_unchanged_with_the_receiver_off(self):
        reference = self.pending()
        self.send(event('payment.declined'))
        off = SettleTableApp(self.path, clock=lambda: self.now, simulation_config=self.cfg, simulation_client=self.kaipay)
        self.addCleanup(off.close)
        client = TransportTestClient(off)
        self.assertEqual(self.shown(client=client), ('PENDING', 'absent'))
        self.kaipay.outcome = {'remote': self.remote(reference, 2, 'AUTHORIZED')}
        self.assertEqual(self.shown(client=client), ('AUTHORIZED', 'absent'))
        direct = self.intent(create=False)
        got = client.get(SIMULATION, {'HTTP_AUTHORIZATION': 'Bearer ' + self.credentials['A']})
        self.assertEqual(json.loads(got['body']), {'ok': True, 'payment_simulation': json.loads(json.dumps(direct))})

    def test_a_result_from_a_callback_answers_200_not_202(self):
        self.pending()
        headers = {'HTTP_AUTHORIZATION': 'Bearer ' + self.credentials['A']}
        self.assertEqual(self.client.get(SIMULATION, headers)['status'], 202)
        self.send(event())
        self.assertEqual(self.client.get(SIMULATION, headers)['status'], 200)

    def test_a_zero_share_stays_no_payment_needed(self):
        self.finalize()
        self.intent('C')
        got = self.client.get(SIMULATION.replace('/B/', '/C/'), {'HTTP_AUTHORIZATION': 'Bearer ' + self.credentials['A']})
        value = json.loads(got['body'])['payment_simulation']
        self.assertEqual((value['state'], value['source']), ('NO_PAYMENT_NEEDED', None))


class RealHttpTests(EventCase):
    """A real server, because it decides what repeated headers look like to the app."""
    def setUp(self):
        super().setUp()

        class Quiet(WSGIRequestHandler):
            def log_message(self, *args):
                pass

        def application(environ, start_response):
            try:
                return self.app(environ, start_response)
            finally:
                self.app.close()  # this thread's database connection
        server = make_server('127.0.0.1', 0, application, handler_class=Quiet)
        self.port = server.server_port
        self.app.allowed_hosts.add(f'127.0.0.1:{self.port}')
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 10)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

    def post(self, raw, *headers):
        connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=10)
        try:
            connection.putrequest('POST', EVENTS_PATH)
            for name, value in (('Content-Type', 'application/json; charset=UTF-8'), ('Content-Length', str(len(raw))), *headers):
                connection.putheader(name, value)
            connection.endheaders(raw)
            response = connection.getresponse()
            response.read()
            return response.status, response.getheader('Webhook-Test-Proof')
        finally:
            connection.close()

    def test_vectors_and_repeated_headers(self):
        identity = ('Webhook-Id', 'aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee')
        signature = ('Webhook-Signature', f't={T},kid={KID},v1={VECTOR_MAC}')
        self.assertEqual(self.post(VECTOR, identity, signature, signature)[0], 401)
        self.assertEqual(self.post(VECTOR, identity, signature, ('Webhook-Signature', 'x'))[0], 401)
        self.assertEqual(self.post(VECTOR, identity, identity, signature)[0], 400)
        self.assertEqual(self.post(VECTOR, identity)[0], 401)
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.post(VECTOR, identity, signature)[0], 200)
        self.assertEqual(self.post(TEST_VECTOR, ('Webhook-Id', 'bbbbbbbb-cccc-4ddd-8eee-ffffffffffff'),
                                   ('Webhook-Signature', f't={T},kid={KID},v1={TEST_MAC}')), (200, TEST_PROOF))
        self.assertEqual(len(self.rows()), 1)


if __name__ == '__main__':
    unittest.main()
