"""Payback mode (SETTLETABLE_CHECKOUT_DEMO_PAYBACK=true): counting TNG payments per amount.

Real SQLite and a loopback stub of the bridge's watch mode; test values only. A count never changes a
money row. The page is covered by ``tools/verify_payment_watch_flow.mjs``.
"""
from contextlib import closing
from dataclasses import replace
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

from settletable import checkout_demo as demo, payment_watch as watch
from settletable.authority import (Authority, AuthorityError, Participant, RecordContribution, RecordTransfer, ReportTransfer,
    ReverseContribution, ReverseTransfer)
from settletable.checkout_demo import CheckoutDemoConfig
from settletable.payment_watch import PaymentWatchClient
from settletable.transport import SettleTableApp
from checkout_demo_stub import StubBridge
import test_checkout_demo_multi as multi
from test_transport import TransportTestClient

WATCH = '/api/meals/meal/payment-watch'
SNAPSHOT = '/api/meals/meal/snapshot'
OBSERVED, MULTI, PAYBACK = multi.OBSERVED, multi.MULTI, demo.PAYBACK_FLAG
DAY = 86_400


class WatchFixture(multi.MultiFixture):
    shares = {'B': 2000, 'C': 2000, 'D': 2350}

    def setUp(self):
        super().setUp()
        self.bridge.close()
        self.bridge = StubBridge(self.bridge_token, watch_mode=True)
        self.addCleanup(self.bridge.close)
        self.bridge.advance(5)  # one computer, one clock
        self.off = self.cfg
        self.cfg = CheckoutDemoConfig(multi.NAMESPACE, self.bridge.base_url, self.bridge_token, observed=True, payback=True)
        self.web = self.make_web()
        self.commands = 0
        self.authority._db.execute('UPDATE sessions SET expires=expires+?', (7 * DAY,))  # longer than a watch

    def make_web(self, config=None, client=None):
        config = config or self.cfg
        app = SettleTableApp(self.path, clock=lambda: self.now, checkout_demo_config=config, payment_watch_client=client)
        self.addCleanup(app.close)
        return TransportTestClient(app)

    def bearer(self, who):
        return {'HTTP_AUTHORIZATION': 'Bearer ' + self.cred.get(who, 'x' * 43)}

    def call(self, method, who='A', web=None, body=None):
        web = web or self.web
        answer = web.get(WATCH, self.bearer(who)) if method == 'GET' else web.post(WATCH, {} if body is None else body, self.bearer(who))
        return answer['status'], answer['json']

    def ok(self, method, web=None):
        status, body = self.call(method, web=web)
        self.assertEqual(status, 200, body)
        result = body['payment_watch']
        result['by'] = {w['amount_sen']: w for w in result['watches']}
        return result

    def start(self, web=None):
        return self.ok('POST', web)

    def read(self, web=None):
        return self.ok('GET', web)

    def numbers(self, amount=2000, result=None):
        w = (result or self.read())['by'][amount]
        return w['seen'], w['confirmed'], w['to_check'], w['unclear']

    def shown(self, who='B', web=None):
        return (web or self.web).get(SNAPSHOT, self.bearer(who))['json']

    def do(self, kind, *args, who='A', **extra):
        self.commands += 1
        return self.apply(kind(f'c{self.commands}', self.snap().revision, *args, **extra), who)

    def record(self, amount, who='B', **extra):
        return self.do(RecordTransfer, who, 'A', amount, **extra).transfer_id

    def later(self, seconds):
        self.now += seconds
        self.bridge.advance(seconds)

    def dump(self):
        with closing(sqlite3.connect(self.path)) as db:
            tables = [t for (t,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
            return {t: [repr(r) for r in db.execute(f'SELECT * FROM "{t}"')] for t in tables if t != 'payment_watches'}

    def refused(self, answer, status, code):
        self.assertEqual((answer[0], answer[1].get('error')), (status, code))
        self.assertNotIn('payment_watch', answer[1])


class ConfigurationTests(unittest.TestCase):
    env = multi.MultiConfigurationTests.env

    def test_exactly_true_with_observed_and_without_multi_mode(self):
        on = {OBSERVED: 'true'}
        self.assertFalse(CheckoutDemoConfig.from_env(self.env(**on)).payback)
        self.assertTrue(CheckoutDemoConfig.from_env(self.env(**on, **{PAYBACK: 'true'})).payback)
        for value in ('1', 'TRUE', 'True', 'false', '0', '', ' true', 'yes'):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'invalid_checkout_demo_configuration'):
                CheckoutDemoConfig.from_env(self.env(**on, **{PAYBACK: value}))
        for others in ({}, {**on, MULTI: 'true'}, {'SETTLETABLE_CHECKOUT_DEMO_ENABLED': None},
                       {**on, 'SETTLETABLE_CHECKOUT_DEMO_ENABLED': '0'}):
            with self.subTest(others=others), self.assertRaisesRegex(ValueError, 'invalid_checkout_demo_configuration'):
                CheckoutDemoConfig.from_env(self.env(**others, **{PAYBACK: 'true'}))
        base = CheckoutDemoConfig.from_env(self.env(**on, **{PAYBACK: 'true'}))
        for change in ({'payback': 1}, {'payback': 'true'}, {'observed': False}, {'multi': True}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                replace(base, **change)

    def test_a_malformed_value_stops_the_app_from_starting(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, self.env(**{OBSERVED: 'true', PAYBACK: 'yes'})):
            with self.assertRaisesRegex(ValueError, 'checkout_demo'):
                SettleTableApp(Path(folder) / 'x.sqlite')


class AccessTests(WatchFixture):
    def test_only_the_organizer_can_read_or_start_and_nobody_else_learns_a_count(self):
        for method in ('GET', 'POST'):
            self.refused(self.call(method, 'nobody'), 401, 'invalid_session')
            self.refused(self.call(method, 'B'), 403, 'forbidden')
        self.refused(self.call('POST', body={'amount_sen': 2000}), 400, 'invalid_input')
        self.assertEqual(self.bridge.calls, [])
        self.start()
        self.bridge.pay(2000)
        self.read()
        for who in 'BA':
            snapshot = self.shown(who)
            self.assertIs(snapshot['payback_enabled'], True)
            self.assertEqual(snapshot['watched_amounts'], [
                {'receiver_id': 'A', 'amount_sen': amount, 'ends_at': '2026-11-18T04:00:05Z'} for amount in (2000, 2350)])
            self.assertFalse(snapshot['checkout_demo_enabled'])
        self.now += DAY
        self.assertEqual(self.shown()['watched_amounts'], [])

    def test_without_the_setting_nothing_new_is_there(self):
        web = self.make_web(self.off)
        self.refused(self.call('GET', 'nobody', web), 401, 'invalid_session')
        for who in 'AB':
            self.refused(self.call('POST', who, web), 503, 'payment_watch_disabled')
            self.assertFalse({'payback_enabled', 'watched_amounts'} & set(self.shown(who, web)))
        self.assertTrue(self.shown('A', web)['checkout_demo_multi'])

    def test_with_the_setting_the_old_demo_is_off(self):
        answer = self.web.get('/api/meals/meal/checkout-demo', self.bearer('A'))
        self.assertEqual((answer['status'], answer['json']['error']), (503, 'checkout_demo_disabled'))


class StartTests(WatchFixture):
    def test_one_watch_per_amount_and_no_money_row_changes(self):
        before = self.dump()
        self.assertEqual((self.read()['startable'], self.bridge.calls), ([2000, 2350], []))
        result = self.start()
        self.assertEqual((result['startable'], result['last_check'], result['available']), ([], 'OK', True))
        self.assertEqual({a: (w['state'], w['owing'], w['seen'], w['fresh']) for a, w in result['by'].items()},
                         {2000: ('WATCHING', ['B', 'C'], 0, True), 2350: ('WATCHING', ['D'], 0, True)})
        self.assertEqual([body['amountMinor'] for _, body in self.puts()], [2000, 2350])
        self.refused(self.call('POST'), 409, 'payment_watch_not_available')
        self.assertEqual(len(self.puts()), 2)
        self.bridge.pay(2000)
        self.read()
        self.assertEqual(self.dump(), before)

    def test_it_needs_a_fully_funded_bill_and_the_organizer_as_the_only_one_owed(self):
        paid = self.snap().contributions[0]
        self.do(ReverseContribution, paid.contribution_id, 'wrong')
        self.do(RecordContribution, 'A', paid.amount_sen - 1, 'card')
        self.assertFalse(self.read()['available'])
        self.refused(self.call('POST'), 409, 'payment_watch_not_available')
        again = next(c for c in self.snap().contributions if c.status == 'active')
        self.do(ReverseContribution, again.contribution_id, 'wrong')
        self.do(RecordContribution, 'A', paid.amount_sen - 3000, 'card')
        self.do(RecordContribution, 'D', 3000, 'card')  # D is owed now too
        self.refused(self.call('POST'), 409, 'payment_watch_not_available')
        self.assertEqual(self.bridge.calls, [])

    def test_a_lost_answer_is_found_again_with_the_same_request(self):
        self.bridge.fail = 'drop'
        result = self.start()
        self.assertEqual((result['last_check'], result['startable']), ('UNAVAILABLE', [2000, 2350]))
        self.assertEqual([w['state'] for w in result['watches']], ['ASKED', 'ASKED'])
        self.assertEqual(self.shown()['watched_amounts'], [])
        self.bridge.fail = None
        # The first request never arrived. The second was never sent, so the bridge does not know it either.
        self.assertEqual([(w['state'], w['reason']) for w in self.read()['watches']], [('REFUSED', 'NOT_STARTED')] * 2)
        self.assertEqual([w['state'] for w in self.start()['watches']], ['WATCHING', 'WATCHING'])
        puts = [path for method, path, *_ in self.bridge.calls if method == 'PUT']
        self.assertEqual(len(puts), 3)
        self.assertEqual(puts[0], puts[1])
        self.assertEqual({w['round'] for w in self.read()['watches']}, {1})

    def test_a_confirmation_between_a_lost_start_and_the_real_one_does_not_hide_a_payment(self):
        self.bridge.fail = 'drop'
        self.start()
        self.later(3600)
        self.record(2000, 'C')
        self.later(3600)
        self.bridge.fail = None
        self.start()
        self.bridge.pay(2000)
        self.assertEqual(self.numbers(), (1, 0, 1, 0))

    def test_a_request_that_reaches_the_bridge_late_still_knows_what_was_confirmed(self):
        self.bridge.fail = 'drop'
        self.start()
        self.bridge.fail = None
        self.assertEqual(self.read()['by'][2000]['reason'], 'NOT_STARTED')
        reference = self.authority._db.execute('SELECT reference FROM payment_watches WHERE amount_sen=2000').fetchone()[0]
        self.bridge._put_watch(reference, 2000)  # the lost request arrives now
        self.bridge.pay(2000)
        self.later(60)
        self.record(2000, 'C')
        self.later(60)
        self.start()
        self.assertEqual(self.numbers(), (1, 1, 0, 0))

    def test_access_is_checked_again_after_the_bridge_answered(self):
        test, inner = self, PaymentWatchClient(self.cfg)

        class Revoking:
            admission = staticmethod(inner.admission)

            def request(self, *args):
                answer = inner.request(*args)
                test.authority._db.execute('UPDATE sessions SET revoked=1')
                return answer
        self.refused(self.call('POST', web=self.make_web(client=Revoking())), 401, 'invalid_session')
        rows = self.authority._db.execute('SELECT state,watch_id FROM payment_watches').fetchall()
        self.assertEqual(rows, [('ASKED', None)] * 2)

    def test_a_refused_amount_is_explained_and_can_be_asked_again(self):
        self.bridge.other_holds.add(2000)
        result = self.start()
        self.assertEqual((result['by'][2000]['state'], result['by'][2000]['reason'], result['by'][2350]['state']),
                         ('REFUSED', 'SAME_AMOUNT_HELD', 'WATCHING'))
        self.assertEqual((result['startable'], result['last_check']), ([2000], 'OK'))
        self.bridge.other_holds.clear()
        self.assertEqual(self.start()['by'][2000]['state'], 'WATCHING')

    def test_a_blocked_bridge_client_stores_nothing(self):
        client = PaymentWatchClient(self.cfg)
        client.suspended = True
        result = self.start(self.make_web(client=client))
        self.assertEqual((result['watches'], result['last_check']), ([], 'UNAVAILABLE'))
        with watch._wire_slot:
            self.assertEqual((self.start()['last_check'], self.read()['last_check']), ('BUSY', 'BUSY'))
        self.assertEqual(self.bridge.calls, [])

    def test_two_starts_at_once_make_one_watch_per_amount(self):
        results, together = [], threading.Barrier(2)

        def go():
            authority = Authority(self.path, clock=lambda: self.now)
            try:
                together.wait()
                result = watch.start_watching(authority, self.cred['A'], 'meal', self.cfg, PaymentWatchClient(self.cfg))
                results.append(result['last_check'])
            except AuthorityError as refused:
                results.append(refused.code)
            finally:
                authority.close()
        threads = [threading.Thread(target=go) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertIn('OK', results)
        self.assertTrue(set(results) <= {'OK', 'BUSY', 'payment_watch_not_available'}, results)
        self.assertEqual(sorted(w['amountMinor'] for w in self.bridge.watches.values()), [2000, 2350])


class CountTests(WatchFixture):
    def setUp(self):
        super().setUp()
        self.start()

    def test_equal_payments_are_counted_and_confirmed_ones_are_taken_off(self):
        self.bridge.pay(2000)
        self.assertEqual(self.numbers(), (1, 0, 1, 0))
        self.assertEqual(self.numbers(2350), (0, 0, 0, 0))
        self.now += 1
        first = self.record(2000)
        # Now only C owes this amount, and the one payment seen was B's: nothing is left to check.
        result = self.read()
        self.assertEqual((self.numbers(result=result), result['by'][2000]['owing']), ((1, 1, 0, 0), ['C']))
        self.bridge.pay(2000)
        self.assertEqual(self.numbers(), (2, 1, 1, 0))
        self.record(2000, 'C')
        result = self.read()
        self.assertEqual((self.numbers(result=result), result['by'][2000]['owing']), ((2, 2, 0, 0), []))
        # A payment taken back is to be checked again.
        self.do(ReverseTransfer, first, 'wrong')
        result = self.read()
        self.assertEqual((self.numbers(result=result), result['by'][2000]['owing']), ((2, 1, 1, 0), ['B']))

    def test_other_amounts_reports_and_earlier_confirmations_do_not_count(self):
        self.now += 1
        self.do(ReportTransfer, 'B', 'A', 2000, who='B')
        self.record(500, 'C')
        self.assertEqual(self.numbers(), (0, 0, 0, 0))
        result = self.read()
        self.assertEqual((result['by'][2000]['owing'], result['startable']), (['B'], [1500]))

    def test_a_confirmation_from_before_the_watch_does_not_count(self):
        self.later(DAY)
        self.record(2000)
        self.read()
        self.later(1)
        self.start()
        self.bridge.pay(2000)
        self.assertEqual(self.numbers(), (1, 0, 1, 0))

    def test_a_changed_notification_is_unclear(self):
        self.bridge.pay(2000, 2)
        self.bridge.change(2000)
        self.assertEqual(self.numbers(), (1, 0, 1, 1))

    def test_silence_keeps_the_last_count_and_marks_it_old(self):
        self.bridge.pay(2000)
        self.assertTrue(self.read()['by'][2000]['fresh'])
        for failure in ('drop', 'store', 'malformed', (200, {'reference': 'x'}), (404, {'error': 'NOT_FOUND'}), (500, b'x')):
            with self.subTest(failure=failure):
                self.bridge.fail = failure
                result = self.read()
                self.assertEqual((result['last_check'], result['by'][2000]['seen'], result['by'][2000]['fresh'],
                                  result['by'][2000]['state']), ('UNAVAILABLE', 1, False, 'WATCHING'))
        self.bridge.fail = None
        self.assertEqual(self.read()['last_check'], 'OK')

    def test_a_lost_bridge_store_stops_the_count(self):
        self.bridge.pay(2000)
        self.read()
        self.bridge.watches.clear()
        stopped = self.read()['by'][2000]
        self.assertEqual((stopped['state'], stopped['reason'], stopped['seen']), ('STOPPED', 'LOST', 1))
        self.assertEqual(self.shown()['watched_amounts'], [])
        calls = len(self.bridge.calls)
        self.read()
        self.assertEqual(len(self.bridge.calls), calls)

    def test_an_answer_for_something_else_stops_the_count(self):
        for change in ({'amountMinor': 1999}, {'watchId': '00000000-0000-4000-8000-000000000000'}):
            with self.subTest(change=change):
                row = next(w for w in self.bridge.watches.values() if w['amountMinor'] == 2000)
                kept = dict(row)
                row.update(change)
                stopped = self.read()['by'][2000]
                self.assertEqual((stopped['state'], stopped['reason']), ('STOPPED', 'MISMATCH'))
                row.update(kept)
                self.authority._db.execute("UPDATE payment_watches SET state='WATCHING'")
                self.authority._db.commit()

    def test_after_the_end_a_new_round_counts_from_zero(self):
        self.bridge.pay(2000)
        self.later(DAY)
        ended = self.read()
        self.assertEqual((ended['by'][2000]['state'], ended['by'][2000]['seen'], ended['startable']), ('ENDED', 1, [2000, 2350]))
        self.now += 1
        again = self.start()['by'][2000]
        self.assertEqual((again['round'], again['state'], again['seen']), (2, 'WATCHING', 0))
        self.bridge.pay(2000)
        self.assertEqual(self.numbers(), (1, 0, 1, 0))
        self.assertEqual(len({w['reference'] for w in self.bridge.watches.values()}), 4)

    def test_a_restart_keeps_everything(self):
        self.bridge.pay(2000)
        self.read()
        with closing(sqlite3.connect(self.path)) as db:
            before = db.execute('SELECT * FROM payment_watches').fetchall()
        self.make_web()
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute('SELECT * FROM payment_watches').fetchall(), before)


class OtherMealTests(WatchFixture):
    def test_the_same_amount_in_two_meals_is_refused_there_and_flagged_here(self):
        self.start()
        self.assertFalse(self.read()['by'][2000]['elsewhere'])
        self.authority.bootstrap('other', (Participant('A', 'Organizer', True), Participant('B', 'Diner B')))
        # Before or after this one, refused or ended: a payment may belong to the other meal, for a week.
        for state, age, blurred in (('REFUSED', -1, True), ('REFUSED', DAY, True), ('ENDED', 2 * DAY, True), ('ENDED', 8 * DAY, False)):
            with self.subTest(state=state, age=age):
                self.authority._db.execute('DELETE FROM payment_watches WHERE meal_id=?', ('other',))
                self.authority._db.execute('''INSERT INTO payment_watches (meal_id,amount_sen,round,receiver_id,reference,
                    asked_at,state) VALUES ('other',2000,1,'A','r',?,?)''', (self.now - age, state))
                self.assertEqual({a: w['elsewhere'] for a, w in self.read()['by'].items()}, {2000: blurred, 2350: False})


class OldDatabaseTests(WatchFixture):
    def test_a_database_with_the_removed_column_still_works(self):
        """The write-off of the old payback mode added a column and a trigger. They stay, unused."""
        self.authority._db.executescript('''
            ALTER TABLE peer_transfers ADD COLUMN written_off_sen INTEGER NOT NULL DEFAULT 0
                CHECK(typeof(written_off_sen)='integer' AND written_off_sen BETWEEN 0 AND 9);
            CREATE TRIGGER prevent_peer_transfers_write_off_tamper BEFORE UPDATE ON peer_transfers
                WHEN NEW.written_off_sen IS NOT OLD.written_off_sen
                BEGIN SELECT RAISE(FAIL, 'immutable transfer columns cannot be modified'); END;''')
        self.authority.close()
        self.authority = Authority(self.path, clock=lambda: self.now)
        self.web = self.make_web()
        self.start()
        self.bridge.pay(2000)
        transfer = self.record(2000)
        self.assertEqual(self.numbers()[1], 1)
        self.do(ReverseTransfer, transfer, 'wrong')
        self.assertEqual(self.numbers()[1], 0)


if __name__ == '__main__':
    unittest.main()
