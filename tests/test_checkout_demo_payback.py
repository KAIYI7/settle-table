"""Payback mode of the checkout demo (SETTLETABLE_CHECKOUT_DEMO_PAYBACK=true).

A diner who owes the organizer can start their own observed checkout before paying. Real SQLite
and a loopback stub of the bridge; test values only. No outcome ever changes a money row. The
page's texts and buttons are covered by ``tools/verify_payback_detection_flow.mjs``.
"""
from contextlib import closing
from dataclasses import replace
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

from settletable import checkout_demo as demo
from settletable.accounts import ACCOUNT_COOKIE, AccountConfig
from settletable.authority import (AccountCredential, Authority, AuthorityError, ConfirmTransfer, DeclineTransfer,
    Participant, RecordContribution, RecordTransfer, ReportTransfer, ReverseContribution, ReverseTransfer, RevokeSession)
from settletable.checkout_demo import CheckoutDemoClient, CheckoutDemoConfig, request_own_exact_amount
from settletable.transport import SettleTableApp
import test_checkout_demo_multi as multi
import test_payment_checkout as kaipay
import test_payment_simulation as sim
from test_transport import TransportTestClient

OWN = '/api/meals/meal/checkout-demo/own'
STATUS = '/api/meals/meal/checkout-demo'
SNAPSHOT = '/api/meals/meal/snapshot'
OBSERVED, MULTI, PAYBACK = multi.OBSERVED, multi.MULTI, demo.PAYBACK_FLAG


class HookedClient:
    """The real client, with a step between the bridge's answer and its storage."""
    def __init__(self, config, after):
        self.inner, self.after = CheckoutDemoClient(config), after

    def admission(self):
        return self.inner.admission()

    def request(self, *args):
        answer = self.inner.request(*args)
        self.after()
        return answer


class PaybackFixture(multi.MultiFixture):
    shares = {'B': 2000, 'C': 2000, 'D': 500}

    def setUp(self):
        super().setUp()
        self.off = self.cfg
        self.cfg = replace(self.cfg, payback=True)
        self.client = CheckoutDemoClient(self.cfg)
        self.app = self.make_app()
        self.web = TransportTestClient(self.app)
        self.commands = 0

    def make_app(self, config=None, client=None, **options):
        config = config or self.cfg
        app = SettleTableApp(self.path, clock=lambda: self.now, checkout_demo_config=config,
                             checkout_demo_client=client or CheckoutDemoClient(config), **options)
        self.addCleanup(app.close)
        return app

    def bearer(self, who):
        return {'HTTP_AUTHORIZATION': 'Bearer ' + self.cred.get(who, 'x' * 43)}

    def start(self, who='B', body=None, web=None, headers=None):
        answer = (web or self.web).post(OWN, {} if body is None else body, headers or self.bearer(who))
        return answer['status'], answer['json']

    def own(self, who='B'):
        return self.start(who)[1]['exact_amount']

    def shown(self, who='B', web=None):
        return (web or self.web).get(SNAPSHOT, self.bearer(who))['json']

    def read(self):
        answer = self.web.get(STATUS, self.bearer('A'))
        self.assertEqual(answer['status'], 200, answer['json'])
        return answer['json']['checkout_demo']

    def do(self, kind, *args, who='A', **extra):
        self.commands += 1
        return self.apply(kind(f'c{self.commands}', self.snap().revision, *args, **extra), who)

    def report(self, amount, who='B'):
        return self.do(ReportTransfer, who, 'A', amount, who=who).report_id

    def record(self, amount, who='B', **extra):
        return self.do(RecordTransfer, who, 'A', amount, **extra).transfer_id

    def bridge_reference(self, who='B'):
        return self.authority._db.execute('SELECT reference FROM checkout_demos WHERE sender_id=?', (who,)).fetchone()[0]

    def dump(self, without=('checkout_demos', 'checkout_demo_offsets')):
        with closing(sqlite3.connect(self.path)) as db:
            tables = [t for (t,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
            return {t: [repr(r) for r in db.execute(f'SELECT * FROM "{t}"')] for t in tables if t not in without}

    def refused(self, answer, status, code):
        self.assertEqual((answer[0], answer[1].get('error')), (status, code))
        self.assertNotIn('exact_amount', answer[1])


class ConfigurationTests(unittest.TestCase):
    env = multi.MultiConfigurationTests.env

    def test_exactly_true_and_only_with_multi_mode(self):
        on = {OBSERVED: 'true', MULTI: 'true'}
        self.assertFalse(CheckoutDemoConfig.from_env(self.env(**on)).payback)
        self.assertTrue(CheckoutDemoConfig.from_env(self.env(**on, **{PAYBACK: 'true'})).payback)
        for value in ('1', 'TRUE', 'True', 'false', '0', '', ' true', 'yes'):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'invalid_checkout_demo_configuration'):
                CheckoutDemoConfig.from_env(self.env(**on, **{PAYBACK: value}))
        for others in ({}, {OBSERVED: 'true'}, {'SETTLETABLE_CHECKOUT_DEMO_ENABLED': None},
                       {**on, 'SETTLETABLE_CHECKOUT_DEMO_ENABLED': '0'}):
            with self.subTest(others=others), self.assertRaisesRegex(ValueError, 'invalid_checkout_demo_configuration'):
                CheckoutDemoConfig.from_env(self.env(**others, **{PAYBACK: 'true'}))
        base = CheckoutDemoConfig.from_env(self.env(**on))
        for change in ({'payback': 1}, {'payback': 'true'}, {'payback': True, 'multi': False}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                replace(base, **change)

    def test_a_malformed_value_stops_the_app_from_starting(self):
        with tempfile.TemporaryDirectory() as folder:
            for value in ('yes', 'true'):  # "true" alone lacks multi mode
                extra = {OBSERVED: 'true', PAYBACK: value, **({MULTI: 'true'} if value == 'yes' else {})}
                with patch.dict(os.environ, self.env(**extra)), self.assertRaisesRegex(ValueError, 'checkout_demo'):
                    SettleTableApp(Path(folder) / 'x.sqlite')


class OffTests(PaybackFixture):
    def test_without_the_setting_nothing_new_is_there(self):
        off = TransportTestClient(self.make_app(self.off))
        self.refused(self.start(web=off, headers=self.bearer('nobody')), 401, 'invalid_session')
        for who in 'BA':
            self.refused(self.start(who, web=off), 503, 'checkout_demo_disabled')
            snapshot = self.shown(who, off)
            self.assertFalse({'payback_enabled', 'exact_amount', 'exact_amount_version'} & set(snapshot))
        self.assertTrue(self.shown('A', off)['checkout_demo_multi'])
        body = {'sender_id': 'B', 'amount_sen': 2000, 'pay_sen': 1999}
        intent = off.post(STATUS, body, self.bearer('A'))['json']['checkout_demo']['intents'][0]
        self.assertNotIn('skipped', intent)
        # Multi mode has none of the new conditions: a waiting report does not matter there.
        self.report(2000, 'C')
        self.assertEqual(off.post(STATUS, {'sender_id': 'C', 'amount_sen': 2000, 'pay_sen': 1998}, self.bearer('A'))['status'], 200)

    def test_without_the_whole_demo_the_route_is_disabled(self):
        app = SettleTableApp(self.path, clock=lambda: self.now)
        self.addCleanup(app.close)
        self.refused(self.start(web=TransportTestClient(app)), 503, 'checkout_demo_disabled')


class WhoMayStartTests(PaybackFixture):
    def nothing_happened(self):
        self.assertEqual((self.frozen(), self.bridge.calls), ([], []))

    def test_a_diner_gets_the_exact_amount_of_their_own_debt(self):
        before = self.dump()
        status, body = self.start()
        self.assertEqual((status, body), (200, {'ok': True, 'exact_amount': {
            'receiver_id': 'A', 'share_sen': 2000, 'pay_sen': 1999, 'state': 'READY', 'expires_at': '2026-11-17T04:10:00Z'}}))
        row = self.authority._db.execute('SELECT sender_id,receiver_id,amount_sen,initiated_by FROM checkout_demos').fetchall()
        self.assertEqual(row, [('B', 'A', 2000, 'B')])
        self.assertEqual([m for m, *_ in self.bridge.calls], ['PUT'])
        self.assertEqual(self.dump(), before)
        self.assertEqual(self.shown()['exact_amount'], body['exact_amount'])

    def test_the_organizer_strangers_and_bad_requests(self):
        other = self.authority.bootstrap('other', (Participant('Z', 'Elsewhere', True), Participant('B', 'Same id')))
        self.cred['elsewhere'] = other.sessions[1].credential
        self.refused(self.start('A'), 403, 'forbidden')
        self.refused(self.start('elsewhere'), 401, 'invalid_session')
        self.refused(self.start('nobody'), 401, 'invalid_session')
        self.refused(self.start(headers={'HTTP_ORIGIN': 'http://localhost:8000'}), 401, 'invalid_session')
        self.refused(self.start(headers={**self.bearer('B'), 'HTTP_X_SETTLETABLE_ACTION': ''}), 400, 'missing_action_header')
        cookie = {'HTTP_COOKIE': 'settletable_session=' + self.cred['B'], 'HTTP_ORIGIN': 'http://elsewhere.test'}
        self.refused(self.start(headers=cookie), 403, 'origin_mismatch')
        for body in ({'amount_sen': 1}, {'sender_id': 'C'}, []):
            self.refused(self.start(body=body), 400, 'invalid_input')
        self.nothing_happened()
        # The function itself refuses the organizer too, not only the route.
        self.assertEqual(self.code(lambda: request_own_exact_amount(
            self.authority, self.cred['A'], 'meal', self.cfg, self.client)), 'forbidden')
        self.nothing_happened()

    def test_an_expired_or_revoked_session(self):
        self.do(RevokeSession, 'B')
        self.refused(self.start('B'), 401, 'invalid_session')
        self.now += 3601
        self.refused(self.start('C'), 401, 'invalid_session')
        self.nothing_happened()

    def test_a_settled_diner(self):
        self.record(2000)
        self.refused(self.start(), 409, 'checkout_demo_stale')
        self.nothing_happened()

    def test_an_unfunded_bill(self):
        contribution = self.snap().contributions[0].contribution_id
        self.do(ReverseContribution, contribution)
        self.do(RecordContribution, 'A', 5000, 'card')  # of RM 55.00
        self.assertTrue(any(t.sender_id == 'B' for t in self.snap().settlement.suggested_transfers))
        self.refused(self.start(), 409, 'exact_amount_not_available')
        self.assertEqual(self.read()['eligible'], [])  # The organizer's offers follow the same rule.
        self.nothing_happened()

    def test_two_people_owed(self):
        self.do(ReverseContribution, self.snap().contributions[0].contribution_id)
        self.do(RecordContribution, 'A', 4500, 'card')
        self.do(RecordContribution, 'D', 1000, 'card')
        self.assertTrue(any((t.sender_id, t.receiver_id) == ('B', 'A') for t in self.snap().settlement.suggested_transfers))
        self.refused(self.start(), 409, 'exact_amount_not_available')
        self.assertEqual(self.web.post(STATUS, {'sender_id': 'B', 'amount_sen': 2000, 'pay_sen': 1999}, self.bearer('A'))
                         ['json']['error'], 'exact_amount_not_available')
        self.nothing_happened()

    def test_a_waiting_report_and_after_it_was_declined(self):
        report = self.report(2000)
        self.refused(self.start(), 409, 'exact_amount_not_available')
        self.assertNotIn('B', self.offers(self.read()))
        self.nothing_happened()
        self.do(DeclineTransfer, report)
        self.assertEqual(self.start()[0], 200)

    def test_a_second_start(self):
        self.start()
        rows, calls = self.frozen(), len(self.bridge.calls)
        self.refused(self.start(), 409, 'exact_amount_not_available')
        for change in (self.bridge.observe_notification, self.bridge.expire):
            change(self.bridge_reference())
            self.read()
            calls = len(self.bridge.calls)
            self.refused(self.start(), 409, 'exact_amount_not_available')
            self.assertEqual((self.frozen(), len(self.bridge.calls)), (rows, calls))

    def test_the_seat_of_an_account_works(self):
        accounts = AccountConfig.from_env('http://localhost:8000', {'SETTLETABLE_ACCOUNTS_ENABLED': '1'})
        web = TransportTestClient(self.make_app(account_config=accounts))
        grant = self.authority.register_password_account('diner@example.org', 'test value for a diner', 'Diner')
        self.authority.bind_meal_membership(AccountCredential(grant.token), self.cred['B'], 'meal')
        cookie = {'HTTP_COOKIE': f'{ACCOUNT_COOKIE}={grant.token}', 'HTTP_ORIGIN': 'http://localhost:8000'}
        status, body = self.start(web=web, headers=cookie)
        self.assertEqual((status, body['exact_amount']['pay_sen']), (200, 1999))

    def test_a_draft_bill(self):
        self.authority.bootstrap('draft', (Participant('A', 'Organizer', True),))
        grants = self.authority.bootstrap('draft2', (Participant('A', 'Organizer', True), Participant('B', 'Diner')))
        answer = self.web.post('/api/meals/draft2/checkout-demo/own', {},
                               {'HTTP_AUTHORIZATION': 'Bearer ' + grants.sessions[1].credential})
        self.assertEqual((answer['status'], answer['json']['error']), (409, 'meal_not_finalized'))


class AccessAfterTheCallTests(PaybackFixture):
    def start_with(self, after):
        return self.start(web=TransportTestClient(self.make_app(client=HookedClient(self.cfg, after))))

    def test_a_session_revoked_while_the_bridge_answers_gets_no_amount(self):
        answer = self.start_with(lambda: self.do(RevokeSession, 'B'))
        self.refused(answer, 401, 'invalid_session')
        self.assertNotIn('1999', json.dumps(answer))
        self.assertEqual([m for m, *_ in self.bridge.calls], ['PUT'])
        # Nothing is lost: the organizer's next read finds the checkout.
        self.assertEqual(self.intents(self.read())['B']['state'], 'AWAITING_EVIDENCE')

    def test_an_account_moved_to_another_seat_while_the_bridge_answers_gets_no_amount(self):
        grant = self.authority.register_password_account('diner@example.org', 'test value for a diner', 'Diner')
        account = AccountCredential(grant.token)
        self.authority.bind_meal_membership(account, self.cred['B'], 'meal')
        client = HookedClient(self.cfg, lambda: self.authority._db.execute(
            "UPDATE account_meal_memberships SET participant_id='C' WHERE meal_id='meal'"))
        self.assertEqual(self.code(lambda: request_own_exact_amount(self.authority, account, 'meal', self.cfg, client)),
                         'forbidden')

    def test_a_session_revoked_before_the_call_sends_nothing(self):
        def revoke(stage):
            if stage == 'checkout_demo_after_intent_commit':
                self.authority._db.execute("UPDATE sessions SET revoked=1 WHERE participant_id='B'")
        with patch.object(self.authority, '_hook', revoke):
            self.assertEqual(self.code(lambda: request_own_exact_amount(
                self.authority, self.cred['B'], 'meal', self.cfg, self.client)), 'invalid_session')
        self.assertEqual(self.bridge.calls, [])


class AnswerTests(PaybackFixture):
    def test_an_uncertain_start_is_read_then_repeated_with_the_same_reference(self):
        self.bridge.fail = 'drop'
        empty = {'receiver_id': 'A', 'share_sen': 2000, 'pay_sen': None, 'state': 'TRY_AGAIN', 'expires_at': None}
        self.assertEqual(self.start(), (202, {'ok': True, 'exact_amount': empty}))
        self.bridge.fail = None
        self.assertEqual(self.start(), (202, {'ok': True, 'exact_amount': empty}))  # checked and absent
        self.assertEqual(self.shown()['exact_amount'], empty)
        status, body = self.start()
        self.assertEqual((status, body['exact_amount']['pay_sen']), (200, 1999))
        methods = [(m, p) for m, p, *_ in self.bridge.calls]
        self.assertEqual([m for m, _ in methods], ['PUT', 'GET', 'PUT'])
        self.assertEqual(len({p for _, p in methods}), 1)

    def test_a_lost_answer_is_found_by_the_read(self):
        lost = HookedClient(self.cfg, lambda: None)
        with patch.object(lost.inner, 'request', side_effect=lambda *a: (
                CheckoutDemoClient(self.cfg).request(*a), {'transport': 'REQUEST_UNKNOWN', 'retry_after': None})[1]):
            self.assertEqual(self.start(web=TransportTestClient(self.make_app(client=lost)))[0], 202)
        # The diner meanwhile paid and reported the full amount. The read still only reads.
        self.report(2000)
        status, body = self.start()
        self.assertEqual((status, body['exact_amount']['state'], body['exact_amount']['pay_sen']), (200, 'READY', 1999))
        self.assertEqual([m for m, *_ in self.bridge.calls], ['PUT', 'GET'])

    def test_a_retry_meets_the_rules_again(self):
        def absent():
            self.bridge.fail = 'drop'
            self.start()
            self.bridge.fail = None
            self.start()
        absent()
        report = self.report(2000)
        calls = len(self.bridge.calls)
        self.refused(self.start(), 409, 'exact_amount_not_available')
        self.do(DeclineTransfer, report)
        self.record(500)
        self.refused(self.start(), 409, 'exact_amount_not_available')  # another share than the frozen one
        self.assertEqual(len(self.bridge.calls), calls)

    def lose(self, who):
        """A start that never arrived, checked and absent. Returns the reserved amount."""
        self.bridge.fail = 'drop'
        self.start(who)
        self.bridge.fail = None
        self.assertEqual(self.own(who)['state'], 'TRY_AGAIN')
        return self.authority._db.execute('SELECT d.amount_sen-o.offset_sen FROM checkout_demos d '
            'JOIN checkout_demo_offsets o USING (meal_id,attempt) WHERE d.sender_id=?', (who,)).fetchone()[0]

    def retry_refused(self, who, share):
        """The debt is the same as at the first try, so only the rule under test can refuse."""
        self.assertIn((who, 'A', share), {(t.sender_id, t.receiver_id, t.amount_sen)
                                          for t in self.snap().settlement.suggested_transfers})
        calls = len(self.bridge.calls)
        self.refused(self.start(who), 409, 'exact_amount_not_available')
        self.assertNotIn(who, self.offers(self.read()))
        self.assertEqual(len(self.bridge.calls), calls)

    def test_a_retry_is_refused_once_its_amount_was_counted_in_another_way(self):
        earlier = self.record(400, 'D')
        self.assertEqual(self.lose('D'), 100)
        self.record(100, 'D', separate_payment=True)
        self.do(ReverseTransfer, earlier)
        self.record(300, 'D', separate_payment=True)
        self.retry_refused('D', 100)

    def test_a_retry_is_refused_once_a_second_person_is_owed(self):
        self.assertEqual(self.lose('B'), 1999)
        self.do(ReverseContribution, self.snap().contributions[0].contribution_id)
        self.do(RecordContribution, 'A', 4500, 'card')
        self.do(RecordContribution, 'D', 1000, 'card')
        self.retry_refused('B', 2000)

    def test_a_busy_read_shows_the_stored_status_and_says_so(self):
        self.own()
        self.bridge.observe_notification(self.bridge_reference())
        self.read()
        self.bridge.ambiguous(self.bridge_reference())
        self.assertTrue(demo._wire_slot.acquire(blocking=False))
        try:
            shown = self.web.get(STATUS, self.bearer('A'))['json']['checkout_demo']
        finally:
            demo._wire_slot.release()
        # The page relies on lastCheck here: this is the old status, not the current one.
        self.assertEqual((shown['lastCheck'], self.intents(shown)['B']['state']), ('BUSY', 'EVIDENCE_DETECTED'))
        self.assertEqual(self.intents(self.read())['B']['bridgeStatus'], 'AMBIGUOUS')

    def test_the_wire_slot_is_free_after_a_failure(self):
        client = CheckoutDemoClient(self.cfg)
        web = TransportTestClient(self.make_app(client=client))
        with patch.object(client, 'request', side_effect=RuntimeError('broken')):
            self.assertGreaterEqual(self.start(web=web)[0], 500)
        self.assertTrue(demo._wire_slot.acquire(blocking=False))
        demo._wire_slot.release()

    def test_refused_for_good(self):
        self.bridge.observed_count = 0
        gone = {'receiver_id': 'A', 'share_sen': 2000, 'pay_sen': None, 'state': 'UNAVAILABLE', 'expires_at': None}
        self.assertEqual(self.start(), (200, {'ok': True, 'exact_amount': gone}))
        self.bridge.observed_count = 50
        self.bridge.other_holds.add(500)
        self.assertEqual(self.own('D')['state'], 'UNAVAILABLE')
        self.bridge.synthetic_mode()
        self.assertEqual(self.own('C'), gone)

    def test_ready_stays_ready_after_the_checkout_ended(self):
        first = self.own()
        for change in (self.bridge.observe_notification, self.bridge.ambiguous, self.bridge.review_expire):
            change(self.bridge_reference())
            self.read()
            self.assertEqual(self.shown()['exact_amount'], first)  # And the diner never sees a detection.

    def test_nothing_stored_while_another_request_is_on_the_wire_or_the_client_cools_down(self):
        self.assertTrue(demo._wire_slot.acquire(blocking=False))
        try:
            self.assertEqual(self.start(), (202, {'ok': True, 'exact_amount': None, 'retry_after': 2}))
            self.record(500, 'D')
            self.refused(self.start('D'), 409, 'checkout_demo_stale')
        finally:
            demo._wire_slot.release()
        client = CheckoutDemoClient(self.cfg)
        web = TransportTestClient(self.make_app(client=client))
        with patch.object(client, 'admission', return_value={'transport': 'UNAVAILABLE', 'retry_after': 7}):
            self.assertEqual(self.start(web=web), (202, {'ok': True, 'exact_amount': None, 'retry_after': 7}))
        self.assertEqual((self.frozen(), self.bridge.calls), ([], []))


class AllocationTests(PaybackFixture):
    def test_equal_shares_get_two_amounts_and_an_expired_one_is_never_given_out_again(self):
        self.assertEqual(self.own('B')['pay_sen'], 1999)
        self.bridge.expire(self.bridge_reference('B'))
        self.read()
        self.assertEqual(self.own('C')['pay_sen'], 1998)

    def test_a_refused_amount_is_not_given_out_again_either(self):
        self.bridge.observed_count = 0
        self.assertEqual(self.own('B')['state'], 'UNAVAILABLE')
        self.bridge.observed_count = 50
        self.assertEqual(self.own('C')['pay_sen'], 1998)

    def test_a_diner_confirmed_only_on_the_bridge_still_owes(self):
        self.own('B')
        self.bridge.observe_notification(self.bridge_reference('B'))
        self.bridge.confirm(self.bridge_reference('B'))
        self.read()
        self.now += 3000  # The bridge's own hold ended long ago.
        self.assertEqual(self.offers(self.read())['C'][2], 1998)  # Neither 2000 nor 1999.
        self.assertEqual(self.own('C')['pay_sen'], 1998)

    def test_the_defence_check_uses_the_same_rule(self):
        self.own('B')
        self.bridge.expire(self.bridge_reference('B'))
        self.read()
        with patch.object(demo, 'allocate_offset', return_value=1):
            self.refused(self.start('C'), 409, 'checkout_demo_conflict')

    def test_the_organizer_can_set_it_and_must_name_the_amount(self):
        body = {'sender_id': 'B', 'amount_sen': 2000, 'pay_sen': 2000}
        self.assertEqual(self.web.post(STATUS, body, self.bearer('A'))['json']['error'], 'checkout_demo_amount_changed')
        self.assertEqual(self.web.post(STATUS, {**body, 'pay_sen': 1999}, self.bearer('A'))['status'], 200)
        self.assertEqual(self.shown()['exact_amount']['pay_sen'], 1999)

    def test_two_diners_at_the_same_time(self):
        start, answers = threading.Barrier(2), {}

        def press(who):
            authority = Authority(self.path, clock=lambda: self.now)
            try:
                start.wait(5)
                for _ in range(40):
                    try:
                        answers[who] = request_own_exact_amount(authority, self.cred[who], 'meal', self.cfg,
                                                                CheckoutDemoClient(self.cfg))['exact_amount']['pay_sen']
                        return
                    except AuthorityError as error:
                        if error.code not in ('busy', 'storage_error'):
                            raise
            finally:
                authority.close()
        with patch.object(demo, '_wire_slot', threading.Semaphore(2)):
            threads = [threading.Thread(target=press, args=(who,)) for who in 'BC']
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(30)
        self.assertEqual(sorted(answers.values()), [1998, 1999])


class OwnConfirmedAmountTests(PaybackFixture):
    """The same number again would look like a payment that is already counted."""
    shares = {'B': 4000, 'C': 1700}

    def test_an_already_confirmed_amount_is_not_asked_for_again(self):
        self.record(2000)
        self.assertEqual(self.offers(self.read())['B'][2], 1999)
        body = {'sender_id': 'B', 'amount_sen': 2000, 'pay_sen': 2000}
        self.assertEqual(self.web.post(STATUS, body, self.bearer('A'))['json']['error'], 'checkout_demo_amount_changed')
        self.assertEqual(self.own()['pay_sen'], 1999)
        self.bridge.observe_notification(self.bridge_reference())
        shown = self.intents(self.read())['B']
        self.assertEqual((shown['skipped'], shown['state']), (False, 'EVIDENCE_DETECTED'))

    def test_only_this_diners_transfers_that_count_now(self):
        self.do(DeclineTransfer, self.report(1500))
        self.do(ReverseTransfer, self.record(1500))
        self.record(1500, 'C')
        self.record(2500)  # B owes 1500, C owes 200
        self.assertEqual(self.own()['pay_sen'], 1500)

    def test_a_reversed_amount_is_free_again(self):
        first = self.record(2000)
        self.record(1000, separate_payment=True)
        self.do(ReverseTransfer, first)
        self.record(1000, separate_payment=True)  # owes 2000 again; only the two 1000s count
        self.assertEqual(self.own()['pay_sen'], 2000)

    def test_without_a_free_amount_the_diner_pays_as_usual(self):
        for amount in range(364, 354, -1):  # 3595 in all, so B owes 405
            self.record(amount, separate_payment=True)
        self.record(41, separate_payment=True)  # owes 364, and 364 to 355 are all counted
        self.refused(self.start(), 409, 'checkout_demo_no_free_amount')
        self.assertNotIn('B', self.offers(self.read()))
        self.do(ConfirmTransfer, self.report(364), separate_payment=True)
        self.assertNotIn('B', {t.sender_id for t in self.snap().settlement.suggested_transfers})


class TenEqualSharesTests(PaybackFixture):
    shares = {p: 1000 for p in 'BCDEFGHIJK'}

    def test_the_one_without_a_free_amount_can_pay_as_usual(self):
        self.assertEqual([self.own(p)['pay_sen'] for p in 'BCDEFGHIJ'], list(range(999, 990, -1)))
        self.refused(self.start('K'), 409, 'checkout_demo_no_free_amount')
        self.do(ConfirmTransfer, self.report(1000, 'K'))
        self.assertNotIn('K', {t.sender_id for t in self.snap().settlement.suggested_transfers})


class PrivacyTests(PaybackFixture):
    def test_no_other_diners_amount_reference_or_state(self):
        for who in 'BD':
            self.own(who)
        self.bridge.observe_notification(self.bridge_reference('B'))
        self.read()
        rows = self.authority._db.execute('SELECT reference,checkout_id FROM checkout_demos').fetchall()
        answer = json.dumps(self.start('C')[1])
        self.assertIn('1998', answer)
        for who in 'BCD':
            snapshot = self.shown(who)
            text = json.dumps(snapshot)
            for secret in [value for row in rows for value in row] + ['PAYMENT_DETECTED', 'NOTIFICATION_UNVERIFIED',
                                                                      'REVIEW', 'AWAITING', 'reference']:
                self.assertNotIn(secret, text)
                self.assertNotIn(secret, answer)
            others = {'B': 1999, 'C': 1998}
            others.pop(who, None)
            for amount in others.values():
                self.assertNotIn(str(amount), text)
            self.assertNotIn('exact_amount_version', snapshot)
        self.assertNotIn('1999', answer)
        for forbidden in ('exact_amount', 'reference'):
            self.assertNotIn(forbidden, self.shown('A'))
        self.assertEqual(self.web.get(STATUS, self.bearer('C'))['status'], 403)


class SnapshotTests(PaybackFixture):
    def test_the_fields_for_each_person_and_no_bridge_call(self):
        self.assertEqual(self.shown('A')['exact_amount_version'], 0)
        snapshot = self.shown('B')
        self.assertTrue(snapshot['payback_enabled'])
        self.assertNotIn('exact_amount', snapshot)
        self.bridge.fail = 'drop'
        self.start()
        self.assertEqual(self.shown('A')['exact_amount_version'], 1)
        self.bridge.fail = None
        self.start()  # Checked absence: no new dispatch.
        self.assertEqual(self.shown('A')['exact_amount_version'], 1)
        self.start()  # The retry updates the same row, and its checkout is found: both must be noticed.
        self.assertEqual(self.shown('A')['exact_amount_version'], 3)
        calls = len(self.bridge.calls)
        self.assertEqual([self.shown('B')['exact_amount'] for _ in range(3)], [self.shown('B')['exact_amount']] * 3)
        self.assertEqual(len(self.bridge.calls), calls)
        self.read()
        self.assertEqual(self.shown('A')['exact_amount_version'], 3)  # A read is not a start.


class ConfirmingTests(PaybackFixture):
    """The organizer confirms once, in SettleTable. The bridge's result never does."""
    def gets(self):
        before = len(self.bridge.calls)
        result = self.read()
        return len(self.bridge.calls) - before, self.intents(result)

    def test_no_detection_outcome_changes_anything_else(self):
        self.own()
        before = self.dump()
        reference = self.bridge_reference()
        for change in (self.bridge.observe_notification, self.bridge.ambiguous, self.bridge.confirm):
            change(reference)
            self.read()
            self.assertEqual(self.dump(), before)
        self.own('C')
        self.bridge.expire(self.bridge_reference('C'))
        self.own('D')
        self.bridge.observe_notification(self.bridge_reference('D'))
        self.bridge.review_expire(self.bridge_reference('D'))
        self.read()
        self.assertEqual(self.dump(), before)

    def test_an_expired_review_does_not_say_whether_the_match_was_clean(self):
        for who, steps in (('B', ()), ('C', (self.bridge.ambiguous,))):
            self.own(who)
            for step in (self.bridge.observe_notification, *steps, self.bridge.review_expire):
                step(self.bridge_reference(who))
        shown = self.gets()[1]
        fields = [{k: shown[who][k] for k in ('state', 'bridgeStatus', 'evidence', 'terminal')} for who in 'BC']
        self.assertEqual(fields, [{'state': 'EXPIRED', 'bridgeStatus': 'REVIEW_EXPIRED',
                                   'evidence': 'NOTIFICATION_UNVERIFIED', 'terminal': True}] * 2)

    def test_after_the_exact_amount_is_confirmed_the_bridge_is_not_asked_again(self):
        self.own()
        self.bridge.observe_notification(self.bridge_reference())
        count, shown = self.gets()
        self.assertEqual((count, shown['B']['skipped']), (1, False))
        self.do(ConfirmTransfer, self.report(1999))
        count, shown = self.gets()
        self.assertEqual((count, shown['B']['skipped']), (0, True))
        self.assertEqual([t.amount_sen for t in self.snap().settlement.suggested_transfers if t.sender_id == 'B'], [1])
        # The last sen is recorded with the existing form, and taken back.
        extra = self.record(1, separate_payment=True)
        self.assertEqual(self.gets()[0], 0)
        self.do(ReverseTransfer, extra)
        self.assertEqual(self.gets()[0], 0)
        self.refused(self.start(), 409, 'exact_amount_not_available')

    def test_a_counted_exact_amount_stays_counted_when_the_debt_rises_above_it_again(self):
        earlier = self.record(1200)
        self.assertEqual(self.own()['pay_sen'], 800)
        self.bridge.observe_notification(self.bridge_reference())
        self.assertEqual(self.gets()[1]['B']['state'], 'EVIDENCE_DETECTED')
        self.do(ConfirmTransfer, self.report(800), separate_payment=True)
        self.do(ReverseTransfer, earlier)
        self.assertIn(('B', 1200), {(t.sender_id, t.amount_sen) for t in self.snap().settlement.suggested_transfers})
        count, shown = self.gets()
        self.assertEqual((count, shown['B']['skipped']), (0, True))

    def test_a_reversed_confirmation_is_watched_again(self):
        self.own()
        transfer = self.record(1999)
        self.assertEqual(self.gets()[0], 0)
        self.do(ReverseTransfer, transfer)
        count, shown = self.gets()
        self.assertEqual((count, shown['B']['skipped']), (1, False))

    def test_a_diner_who_owes_nothing_more_is_not_read(self):
        self.own()
        self.record(2000)
        count, shown = self.gets()
        self.assertEqual((count, shown['B']['skipped']), (0, True))

    def test_report_and_notification_in_either_order_and_other_amounts(self):
        # Report first, then the notification.
        self.own('B')
        report = self.report(1999, 'B')
        self.bridge.observe_notification(self.bridge_reference('B'))
        self.assertEqual(self.gets()[1]['B']['state'], 'EVIDENCE_DETECTED')
        self.do(ConfirmTransfer, report)
        # Notification first, and the full amount reported.
        self.own('C')
        self.bridge.observe_notification(self.bridge_reference('C'))
        self.assertEqual(self.gets()[1]['C']['state'], 'EVIDENCE_DETECTED')
        self.do(ConfirmTransfer, self.report(2000, 'C'))
        # Paid late, without any notification: the report still works.
        self.own('D')
        self.bridge.expire(self.bridge_reference('D'))
        self.assertEqual(self.gets()[1]['D']['state'], 'EXPIRED')
        self.do(ConfirmTransfer, self.report(500, 'D'))
        left = {t.sender_id: t.amount_sen for t in self.snap().settlement.suggested_transfers}
        self.assertEqual(left, {'B': 1})

    def test_without_a_report_the_organizer_records_it_once(self):
        self.own()
        self.bridge.observe_notification(self.bridge_reference())
        self.read()
        self.record(1999)
        with self.assertRaises(AuthorityError) as caught:
            self.record(1)
        self.assertEqual(caught.exception.code, 'possible_double_count')


class WithKaiPayTests(PaybackFixture):
    """Both features on, with two stubs. Neither result reaches the other."""
    def test_the_two_results_stay_apart(self):
        fake = kaipay.FakeKaiPay()
        self.addCleanup(fake.close)
        web = TransportTestClient(self.make_app(simulation_config=sim.config(fake.origin),
                                                payment_checkout_origin=kaipay.ORIGIN))
        self.assertEqual(self.start(web=web)[0], 200)
        self.bridge.observe_notification(self.bridge_reference())
        self.assertEqual(self.intents(web.get(STATUS, self.bearer('A'))['json']['checkout_demo'])['B']['state'],
                         'EVIDENCE_DETECTED')
        self.assertEqual(fake.calls, [])
        settlement, rows = self.snap().settlement, self.authority._db.execute('SELECT * FROM checkout_demos').fetchall()
        calls = len(self.bridge.calls)
        web.post(kaipay.path('B'), {}, self.bearer('B'))
        reference = fake.calls[-1][2]
        fake.pay(reference, amount=2000)
        result = web.get(kaipay.path('B', route='payment-simulation'), self.bearer('B'))['json']['payment_simulation']
        self.assertEqual(result['state'], 'AUTHORIZED')
        self.assertEqual((self.snap().settlement, self.authority._db.execute('SELECT * FROM checkout_demos').fetchall(),
                          len(self.bridge.calls)), (settlement, rows, calls))


if __name__ == '__main__':
    unittest.main()
