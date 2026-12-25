"""Closing the last 1 to 9 sen of an exact amount (payback mode of the checkout demo).

The organizer confirms RM 19.99 for a share of RM 20.00 and the missing sen closes with it: one row,
one reversal. Real SQLite and a loopback stub of the bridge; test values only. The page's texts and
buttons are covered by ``tools/verify_payback_detection_flow.mjs``.
"""
from contextlib import closing
import io
import json
from pathlib import Path
import random
import re
import sqlite3
import threading
import unittest
from unittest.mock import patch
import urllib.error

from settletable import admin
from settletable.authority import (AccountCredential, Authority, AuthorityError, RecordContribution,
    RecordTransfer, ReportTransfer, ReverseContribution, ReverseTransfer)
from settletable.checkout_demo import CheckoutDemoClient, current_settlement
from settletable.funding import ParticipantNetBalance
from settletable.settlement import PeerTransferRecord, compute_settlement
from settletable.transport import SettleTableApp
from test_checkout_demo_payback import PaybackFixture
from test_transport import TransportTestClient
from tools.backup_restore import perform_quiescent_backup, perform_verified_restore

APPLY = '/api/meals/meal/apply'
TRIGGER = 'prevent_peer_transfers_write_off_tamper'


class WriteOffFixture(PaybackFixture):
    """Payments go over HTTP, because the setting is checked there."""
    def send(self, kind, who='A', web=None, command_id=None, **fields):
        self.commands += 1
        body = {'kind': kind, 'command_id': command_id or f'w{self.commands}', 'expected_revision': self.snap().revision,
                **fields}
        answer = (web or self.web).post(APPLY, body, self.bearer(who))
        return answer['status'], answer['json']

    def confirm(self, report, who='A', web=None, **fields):
        return self.send('ConfirmTransfer', who, web, report_id=report, **fields)

    def direct(self, amount, sender='B', receiver='A', who='A', web=None, **fields):
        return self.send('RecordTransfer', who, web, sender_id=sender, receiver_id=receiver, amount_sen=amount,
                         note=None, **fields)

    def balances(self):
        settlement = self.snap().settlement
        self.assertEqual(sum(b.outstanding_net_balance_sen for b in settlement.outstanding_net_balances),
                         -self.snap().funding.unfunded_sen)
        return {b.participant_id: b.outstanding_net_balance_sen for b in settlement.outstanding_net_balances}

    def suggested(self):
        return {(t.sender_id, t.receiver_id, t.amount_sen) for t in self.snap().settlement.suggested_transfers}

    def paid_by(self, **amounts):
        """The same restaurant bill, paid by these people instead."""
        self.do(ReverseContribution, self.snap().contributions[0].contribution_id)
        for who, amount in amounts.items():
            self.do(RecordContribution, who, amount, 'card')

    def rows(self):
        return self.authority._db.execute('''SELECT sender_id, receiver_id, amount_sen, written_off_sen, status
            FROM peer_transfers ORDER BY created_at, rowid''').fetchall()

    def ok(self, answer):
        self.assertEqual(answer[0], 200, answer[1])
        return answer[1]

    def unchanged(self, call, status=409, code='write_off_not_available'):
        before = self.dump(without=())
        answer = call()
        self.assertEqual((answer[0], answer[1].get('error')), (status, code))
        self.assertEqual(self.dump(without=()), before)


class OffTests(WriteOffFixture):
    def test_the_field_is_refused_and_nothing_is_stored(self):
        self.own()
        report = self.report(1999)
        plain = SettleTableApp(self.path, clock=lambda: self.now)
        self.addCleanup(plain.close)
        for web in (TransportTestClient(self.make_app(self.off)), TransportTestClient(plain)):
            self.unchanged(lambda: self.confirm(report, web=web, write_off_sen=1))
            self.unchanged(lambda: self.direct(1999, web=web, separate_payment=True, write_off_sen=1))
        # Without the field the same report is confirmed as ever.
        self.ok(self.confirm(report, web=web))
        self.assertEqual((self.rows(), self.balances()['B']), ([('B', 'A', 1999, 0, 'confirmed')], -1))

    def test_the_library_refuses_it_unless_told_that_the_mode_is_on(self):
        self.own()
        with self.assertRaises(AuthorityError) as caught:
            self.record(1999, write_off_sen=1)
        self.assertEqual((caught.exception.code, self.rows()), ('write_off_not_available', []))

    def test_answers_without_a_write_off_do_not_have_the_field(self):
        self.record(1200)
        for web in (self.web, TransportTestClient(self.make_app(self.off))):
            snapshot = self.shown('A', web)
            self.assertEqual(len(snapshot['transfers']), 1)
            self.assertNotIn('written_off', json.dumps(snapshot))


class SettledTests(WriteOffFixture):
    def closed(self, who='B', amount=1999, sen=1):
        self.assertEqual(self.rows()[-1], (who, 'A', amount, sen, 'confirmed'))
        self.assertEqual(self.balances()[who], 0)
        self.assertNotIn(who, {t.sender_id for t in self.snap().settlement.suggested_transfers})

    def test_report_first(self):
        self.own()
        before = self.balances()
        self.ok(self.confirm(self.report(1999), write_off_sen=1))
        self.closed()
        # The other diners' amounts did not move, and the money shown is the money that arrived.
        self.assertEqual(self.balances(), {**before, 'B': 0, 'A': before['A'] - 2000})
        money = {b.participant_id: (b.confirmed_sent_sen, b.confirmed_received_sen)
                 for b in self.snap().settlement.outstanding_net_balances}
        self.assertEqual((money['B'], money['A']), ((1999, 0), (0, 1999)))
        for who in 'ABC':
            snapshot = self.shown(who)
            for transfers in (snapshot['transfers'], snapshot['settlement']['transfers']):
                self.assertEqual([(t['amount_sen'], t['written_off_sen']) for t in transfers], [(1999, 1)])

    def test_clear_match_without_a_report(self):
        self.own()
        self.bridge.observe_notification(self.bridge_reference())
        self.read()
        self.ok(self.direct(1999, write_off_sen=1))
        self.closed()
        self.assertTrue(self.intents(self.read())['B']['skipped'])

    def test_after_an_expired_review_and_a_late_payment(self):
        self.own()
        self.bridge.observe_notification(self.bridge_reference())
        self.bridge.review_expire(self.bridge_reference())
        self.own('C')
        self.bridge.expire(self.bridge_reference('C'))
        self.read()
        self.now += 1800
        self.ok(self.direct(1999, write_off_sen=1))
        self.closed()
        self.ok(self.confirm(self.report(1998, 'C'), write_off_sen=2))
        self.closed('C', 1998, 2)

    def test_the_meal_is_settled(self):
        self.assertEqual([self.own(who)['pay_sen'] for who in 'BC'], [1999, 1998])
        for who, amount in (('B', 1999), ('C', 1998)):
            self.assertFalse(self.snap().settlement.is_settled)
            self.ok(self.confirm(self.report(amount, who), write_off_sen=2000 - amount))
        self.record(500, 'D')
        self.assertTrue(self.snap().settlement.is_settled)
        self.assertEqual(set(self.balances().values()), {0})

    def test_never_without_the_field(self):
        self.own()
        self.ok(self.confirm(self.report(1999)))
        self.assertEqual((self.rows()[-1][3], self.balances()['B']), (0, -1))

    def test_a_reversal_brings_back_the_whole_share(self):
        self.own()
        before = self.balances()
        self.ok(self.confirm(self.report(1999), write_off_sen=1))
        self.do(ReverseTransfer, self.snap().transfers[0].transfer_id)
        self.assertEqual(self.balances(), before)
        self.assertEqual(self.rows(), [('B', 'A', 1999, 1, 'reversed')])
        # And the same amount can be confirmed again, with its sen.
        self.ok(self.direct(1999, write_off_sen=1))
        self.closed()

    def test_a_repeated_request_counts_once(self):
        self.own()
        report = self.report(1999)
        body = {'kind': 'ConfirmTransfer', 'command_id': 'again', 'expected_revision': self.snap().revision,
                'report_id': report, 'write_off_sen': 1}
        answers = [self.web.post(APPLY, body, self.bearer('A')) for _ in range(2)]
        self.assertEqual([a['status'] for a in answers], [200, 200])
        self.assertEqual(answers[0]['json'], answers[1]['json'])
        # Also after the mode was switched off: the payment is recorded, so the answer must not deny it.
        later = TransportTestClient(self.make_app(self.off)).post(APPLY, body, self.bearer('A'))
        self.assertEqual((later['status'], later['json']), (200, answers[0]['json']))
        self.assertEqual(len(self.rows()), 1)
        changed = self.web.post(APPLY, {**body, 'write_off_sen': 2}, self.bearer('A'))
        self.assertEqual((changed['status'], changed['json']['error']), (409, 'command_conflict'))


class SeparatePaymentTests(WriteOffFixture):
    shares = {'B': 2000, 'C': 800, 'D': 500}

    def test_with_another_confirmed_payment(self):
        self.record(1200)  # leaves 800, the same as C's share, so the exact amount is lower
        exact = self.own()
        self.assertEqual((exact['pay_sen'], exact['share_sen']), (799, 800))
        report = self.report(799)
        self.unchanged(lambda: self.confirm(report, write_off_sen=1), 409, 'possible_double_count')
        self.ok(self.confirm(report, separate_payment=True, write_off_sen=1))
        self.assertEqual(self.balances()['B'], 0)

    def test_another_reduction_that_would_settle_a_changed_debt(self):
        """The amount is right and the sum is the whole debt, but only 1 sen was taken off."""
        earlier = self.record(1200)
        self.assertEqual(self.own()['pay_sen'], 799)
        self.do(ReverseTransfer, earlier)
        self.record(1199)
        self.assertEqual(self.balances()['B'], -801)
        self.unchanged(lambda: self.direct(799, separate_payment=True, write_off_sen=2))

    def test_an_exact_amount_that_already_counts(self):
        """The debt and the suggestion equal the share again, but this amount was confirmed before."""
        earlier = self.record(1200)
        self.assertEqual(self.own()['pay_sen'], 799)
        self.record(799, separate_payment=True)
        self.do(ReverseTransfer, earlier)
        self.record(401, separate_payment=True)
        self.assertEqual({t.sender_id: t.amount_sen for t in self.snap().settlement.suggested_transfers}['B'], 800)
        self.unchanged(lambda: self.direct(799, separate_payment=True, write_off_sen=1))
        report = self.report(799)
        self.unchanged(lambda: self.confirm(report, separate_payment=True, write_off_sen=1))


class ConditionTests(WriteOffFixture):
    """Each condition fails on its own and changes nothing."""
    def test_another_amount_or_another_reduction(self):
        self.own()
        for amount, sen in ((1998, 1), (1998, 2), (2000, 1), (1990, 9), (1, 1), (1999, 2), (1999, 9)):
            with self.subTest(amount=amount, sen=sen):
                self.unchanged(lambda: self.direct(amount, write_off_sen=sen))
        report = self.report(1998)
        for sen in (1, 2):
            self.unchanged(lambda: self.confirm(report, write_off_sen=sen))

    def test_not_a_number_from_1_to_9(self):
        self.own()
        report = self.report(1999)
        for value in (0, 10, -1, '1', True, None, [1]):
            with self.subTest(value=value):
                self.unchanged(lambda: self.confirm(report, write_off_sen=value), 400, 'invalid_input')
                self.unchanged(lambda: self.direct(1999, separate_payment=True, write_off_sen=value), 400, 'invalid_input')
        for value in (0, 10, '1', True):  # the library itself, without the web layer
            with self.subTest(library=value), self.assertRaises(AuthorityError) as caught:
                self.record(1999, write_off_sen=value)
            self.assertEqual(caught.exception.code, 'invalid_input')

    def test_no_checkout(self):
        self.unchanged(lambda: self.direct(1999, write_off_sen=1))
        report = self.report(1999)
        self.unchanged(lambda: self.confirm(report, write_off_sen=1))

    def test_a_checkout_that_was_never_created(self):
        self.bridge.fail = 'store'
        self.assertEqual(self.own()['state'], 'TRY_AGAIN')
        self.bridge.fail = None
        row = self.authority._db.execute('''SELECT d.amount_sen, o.offset_sen, d.checkout_id FROM checkout_demos d
            JOIN checkout_demo_offsets o USING (meal_id, attempt)''').fetchall()
        self.assertEqual(row, [(2000, 1, None)])
        self.unchanged(lambda: self.direct(1999, write_off_sen=1))

    def test_another_diners_checkout(self):
        self.own()  # B's; C owes the same share
        self.unchanged(lambda: self.direct(1999, 'C', write_off_sen=1))
        report = self.report(1999, 'C')
        self.unchanged(lambda: self.confirm(report, write_off_sen=1))

    def test_a_changed_debt(self):
        self.own()
        report = self.report(1999)
        earlier = self.record(5, separate_payment=True)
        self.unchanged(lambda: self.confirm(report, separate_payment=True, write_off_sen=1))
        self.unchanged(lambda: self.direct(1990, separate_payment=True, write_off_sen=5))
        self.do(ReverseTransfer, earlier)
        self.ok(self.confirm(report, write_off_sen=1))

    def test_another_amount_that_would_settle_a_changed_debt(self):
        """The reduction is right and the sum is the whole debt, but nobody was asked for this amount."""
        self.own()
        self.record(5)
        self.unchanged(lambda: self.direct(1994, separate_payment=True, write_off_sen=1))

    def test_a_checkout_for_another_receiver(self):
        """No request can store such a checkout, so the row is changed by hand."""
        self.own()
        self.authority._db.execute("UPDATE checkout_demos SET receiver_id='D'")
        self.unchanged(lambda: self.direct(1999, write_off_sen=1))

    def test_a_debt_that_is_now_owed_to_someone_else(self):
        """The debt still equals the share, but it is not suggested to the organizer any more."""
        self.own()
        report = self.report(1999)
        self.paid_by(A=2500, D=3000)
        self.assertEqual(self.balances()['B'], -2000)
        self.assertNotIn(('B', 'A', 2000), self.suggested())
        self.unchanged(lambda: self.confirm(report, write_off_sen=1))

    def test_the_person_paid_is_not_the_organizer(self):
        """No request can store such a checkout, so the row is changed by hand."""
        self.own()
        self.paid_by(A=1000, C=2000, D=2500)
        self.assertIn(('B', 'D', 2000), self.suggested())
        self.authority._db.execute("UPDATE checkout_demos SET receiver_id='D'")
        self.unchanged(lambda: self.direct(1999, receiver='D', write_off_sen=1))
        report = self.do(ReportTransfer, 'B', 'D', 1999, who='B').report_id
        self.unchanged(lambda: self.confirm(report, 'D', write_off_sen=1))

    def test_not_the_receiver(self):
        self.own()
        report = self.report(1999)
        self.unchanged(lambda: self.confirm(report, 'C', write_off_sen=1), 403, 'not_the_recipient')
        self.unchanged(lambda: self.direct(1999, who='C', write_off_sen=1), 403, 'forbidden')


class SplitDebtTests(WriteOffFixture):
    shares = {'B': 2000, 'C': 1500, 'D': 100}

    def test_only_a_part_of_the_debt_goes_to_the_organizer(self):
        """The suggestion equals the share, but the diner owes more than that."""
        earlier = self.record(500)
        self.assertEqual(self.own()['pay_sen'], 1499)
        self.do(ReverseTransfer, earlier)
        self.paid_by(A=2500, C=1500, D=600)
        self.assertEqual((self.balances()['B'], self.suggested()), (-2000, {('B', 'A', 1500), ('B', 'D', 500)}))
        report = self.report(1499)
        self.unchanged(lambda: self.confirm(report, write_off_sen=1))


class SixPlacesTests(WriteOffFixture):
    def test_every_place_that_reads_transfers_gives_the_same_balance(self):
        self.own()
        last = self.report(1)
        self.ok(self.confirm(self.report(1999), write_off_sen=1))
        expected = {'A': 2500, 'B': 0, 'C': -2000, 'D': -500}
        self.assertEqual(self.balances(), expected)  # snapshot
        db = self.authority._db
        state = json.loads(db.execute("SELECT state FROM meals WHERE id='meal'").fetchone()[0])
        people = db.execute("SELECT id, name, organizer, active FROM participants WHERE meal_id='meal'").fetchall()
        for settlement in (current_settlement(self.authority, 'meal', state),
                           self.authority._settlement_for('meal', state, people)[0]):
            self.assertEqual({b.participant_id: b.outstanding_net_balance_sen
                              for b in settlement.outstanding_net_balances}, expected)
        # Recording, reporting and confirming each compute the balances themselves.
        for call in (lambda: self.direct(1, separate_payment=True),
                     lambda: self.send('ReportTransfer', 'B', sender_id='B', receiver_id='A', amount_sen=1, note=None),
                     lambda: self.confirm(last, separate_payment=True)):
            self.unchanged(call, 400, 'not_a_debtor')


class ReversalGuardTests(WriteOffFixture):
    def test_a_restaurant_payment_that_the_written_off_sen_still_needs(self):
        self.paid_by(A=1999)
        rest = self.do(RecordContribution, 'A', 3501, 'card', separate_payment=True).contribution_id
        self.own()
        transfer = self.ok(self.confirm(self.report(1999), write_off_sen=1))['transfer_id']
        # RM 19.99 would stay paid, but RM 20.00 of it is already settled.
        self.unchanged(lambda: self.send('ReverseContribution', contribution_id=rest, reason=None),
                       409, 'active_peer_transfers_exist')
        self.do(ReverseTransfer, transfer)
        self.record(1999)  # without a write-off it fits exactly
        self.ok(self.send('ReverseContribution', contribution_id=rest, reason=None))


class SettlementTests(unittest.TestCase):
    def transfer(self, sender, receiver, amount, sen, status='confirmed'):
        return PeerTransferRecord('t', 'c', sender, receiver, amount, None, 1.0, 'A', status, written_off_sen=sen)

    def test_only_confirmed_transfers_and_real_money_in_the_sums(self):
        base = tuple(ParticipantNetBalance(*values) for values in (
            ('A', 'A', True, 3000, 1000, 2000), ('B', 'B', True, 0, 2000, -2000)))
        for status, left in (('confirmed', 0), ('reversed', 2000)):
            result = compute_settlement(base_net_balances=base, unfunded_sen=0,
                                        transfers=(self.transfer('B', 'A', 1997, 3, status),))
            self.assertEqual([b.outstanding_net_balance_sen for b in result.outstanding_net_balances], [left, -left])
            self.assertEqual(result.is_settled, not left)
            money = 1997 if status == 'confirmed' else 0
            self.assertEqual([(b.confirmed_sent_sen, b.confirmed_received_sen)
                              for b in result.outstanding_net_balances], [(0, money), (money, 0)])


class RandomTests(WriteOffFixture):
    shares = {'B': 2000, 'C': 2000, 'D': 500, 'E': 2000, 'F': 1999, 'G': 7}

    def run_with(self, seed):
        rng = random.Random(seed)
        closed = refused = 0
        exact = {who: self.own(who) for who in self.shares}
        sent = {}
        contributions = {self.snap().contributions[0].contribution_id: ('A', 9506)}
        for step in range(150):
            who = rng.choice(list(self.shares))
            action = rng.choice((0, 0, 0, 0, 2, 3, 3, 3, 4, 4, 5))
            revision = self.snap().revision
            command_id = f'r{step}'
            try:
                if action == 0:
                    amount, sen = exact[who]['pay_sen'], exact[who]['share_sen'] - exact[who]['pay_sen']
                    if not sen:
                        continue
                    done = self.authority.apply(self.cred['A'], 'meal', RecordTransfer(command_id, revision, who, 'A',
                        amount, None, True, sen), write_off=True)
                    sent[done.transfer_id] = (who, 'A', amount, sen)
                    closed += 1
                elif action == 2:
                    to = rng.choice('ABCDEFG')
                    amount = rng.randint(1, 900)
                    done = self.authority.apply(self.cred['A'], 'meal',
                                                RecordTransfer(command_id, revision, who, to, amount, None, True))
                    sent[done.transfer_id] = (who, to, amount, 0)
                elif action == 3 and sent:
                    gone = rng.choice(list(sent))
                    self.authority.apply(self.cred['A'], 'meal', ReverseTransfer(command_id, revision, gone))
                    del sent[gone]
                elif action == 4:
                    payer = rng.choice('AAAAABC')
                    amount = rng.choice((rng.randint(1, 5000), self.snap().funding.unfunded_sen or 1))
                    done = self.authority.apply(self.cred['A'], 'meal',
                                                RecordContribution(command_id, revision, payer, amount, 'cash', True))
                    contributions[done.contribution_id] = (payer, amount)
                elif action == 5 and contributions:
                    gone = rng.choice(list(contributions))
                    self.authority.apply(self.cred['A'], 'meal', ReverseContribution(command_id, revision, gone))
                    del contributions[gone]
            except AuthorityError:
                refused += 1
            # The same sums, worked out here from what was accepted.
            expected = {'A': -1000, **{p: -share for p, share in self.shares.items()}}
            for payer, amount in contributions.values():
                expected[payer] += amount
            for sender, receiver, amount, sen in sent.values():
                expected[sender] += amount + sen
                expected[receiver] -= amount + sen
            self.assertEqual(self.balances(), expected, (seed, step))
        self.assertGreater(closed, 5)
        self.assertGreater(refused, 10)

    def test_the_balances_always_match_the_unfunded_amount(self):
        self.run_with(20261225)

    def test_with_other_random_choices(self):
        self.run_with(7)

    def test_with_more_random_choices(self):
        self.run_with(2000)


class OldDatabaseTests(WriteOffFixture):
    def make_old(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(f'DROP TRIGGER {TRIGGER}')
            db.execute('ALTER TABLE peer_transfers DROP COLUMN written_off_sen')

    def columns(self):
        with closing(sqlite3.connect(self.path)) as db:
            return ([c[1] for c in db.execute('PRAGMA table_info(peer_transfers)')].count('written_off_sen'),
                    db.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='trigger' AND name=?", (TRIGGER,)).fetchone()[0])

    def test_the_column_comes_once_and_old_rows_read_as_0(self):
        command = RecordTransfer('old', self.snap().revision, 'B', 'A', 1200, 'cash')
        first = self.apply(command)
        stored = self.authority._db.execute("SELECT body FROM commands WHERE command_id='old'").fetchone()[0]
        self.assertNotIn('write_off', stored if isinstance(stored, str) else stored.decode())
        before = self.balances()
        self.authority.close()
        self.make_old()
        self.assertEqual(self.columns(), (0, 0))
        for _ in range(2):
            self.authority = Authority(self.path, clock=lambda: self.now)
            self.assertEqual((self.columns(), self.rows(), self.balances()),
                             ((1, 1), [('B', 'A', 1200, 0, 'confirmed')], before))
            # The request saved before the change is still recognised as the same one.
            self.assertEqual(self.apply(command).transfer_id, first.transfer_id)
            self.authority.close()
        self.authority = Authority(self.path, clock=lambda: self.now)
        self.do(ReverseTransfer, first.transfer_id)
        self.own()
        self.ok(self.direct(1999, write_off_sen=1))
        self.assertEqual(self.balances()['B'], 0)

    def test_two_connections_that_start_together(self):
        self.authority.close()
        for round_number in range(8):
            self.make_old()
            barrier, failures = threading.Barrier(2), []

            def start():
                barrier.wait(timeout=10)
                try:
                    Authority(self.path).close()
                except Exception as error:  # noqa: BLE001 - reported below
                    failures.append(repr(error))
            threads = [threading.Thread(target=start) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=30)
            self.assertEqual((failures, self.columns()), ([], (1, 1)), round_number)

    def test_the_value_cannot_be_changed_or_be_out_of_range(self):
        self.own()
        transfer = self.ok(self.confirm(self.report(1999), write_off_sen=1))['transfer_id']
        db = self.authority._db
        for statement in ("UPDATE peer_transfers SET written_off_sen=0", "UPDATE peer_transfers SET written_off_sen=2",
                          "UPDATE peer_transfers SET written_off_sen=0, status='reversed', reversed_at=1, reversed_by='A', "
                          "reversal_command_id='x'", "DELETE FROM peer_transfers"):
            with self.subTest(statement=statement), self.assertRaises(sqlite3.DatabaseError):
                db.execute(statement)
        for value in (-1, 10, 1.5, 'x', None):
            with self.subTest(value=value), self.assertRaises(sqlite3.IntegrityError):
                db.execute("""INSERT INTO peer_transfers (meal_id,transfer_id,command_id,sender_id,receiver_id,amount_sen,
                    created_at,created_by,status,written_off_sen) VALUES ('meal','t2','c2','B','A',5,1,'A','confirmed',?)""",
                           (value,))
        self.assertEqual(self.rows(), [('B', 'A', 1999, 1, 'confirmed')])
        self.do(ReverseTransfer, transfer)


class ErasureAndBackupTests(WriteOffFixture):
    def setUp(self):
        super().setUp()
        self.own()
        self.ok(self.confirm(self.report(1999), write_off_sen=1))

    def cli(self, command, *argv):
        def run(*more):
            out, err = io.StringIO(), io.StringIO()
            code = admin.main([command, '--db', str(self.path), *argv, *more], out=out, err=err)
            self.assertEqual((code, err.getvalue()), (0, ''), out.getvalue())
            return out.getvalue()
        run('--confirm', re.search(r'--confirm ([0-9a-f]{8})', run())[1])

    def triggers(self):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("SELECT name, sql FROM sqlite_master WHERE type='trigger' ORDER BY name").fetchall()

    def test_deleting_the_meal(self):
        triggers = self.triggers()
        self.authority.close()
        self.cli('delete-meal', '--meal', 'meal')
        self.assertEqual(self.triggers(), triggers)
        self.assertIn(TRIGGER, [name for name, _ in triggers])
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM peer_transfers').fetchone(), (0,))

    def test_deleting_an_account_and_a_diners_name_keep_the_sen(self):
        account = self.authority.register_password_account('bob@example.com', 'correct horse battery', 'Bob')
        self.authority.bind_meal_membership(AccountCredential(account.token), self.cred['B'], 'meal')
        balances = self.balances()
        self.authority.close()
        self.cli('delete-account', '--account', account.account_id, '--keep-meals')
        self.cli('remove-diner', '--meal', 'meal', '--diner', 'B')
        self.authority = Authority(self.path, clock=lambda: self.now)
        self.assertEqual((self.rows(), self.balances()), ([('B', 'A', 1999, 1, 'confirmed')], balances))

    def test_backup_and_restore(self):
        rows, balances = self.rows(), self.balances()
        self.authority.close()
        folder = Path(self.temp.name)
        (folder / 'photos').mkdir()
        with patch('tools.backup_restore.urllib.request.urlopen', side_effect=urllib.error.URLError('refused')), \
                patch('tools.backup_restore.shutil.which', return_value=None):
            manifest = perform_quiescent_backup(self.path, folder / 'photos', folder / 'backups')
            restored = folder / 'restored.sqlite'
            result = perform_verified_restore(manifest, restored, folder / 'restored_photos', confirm_stopped=True)
        self.assertEqual(result['status'], 'ok')
        self.path = restored
        self.authority = Authority(restored, clock=lambda: self.now)
        self.assertEqual((self.rows(), self.balances()), (rows, balances))
        self.assertIn(TRIGGER, [name for name, _ in self.triggers()])


class VersionTests(WriteOffFixture):
    def version(self):
        return self.shown('A')['exact_amount_version']

    def test_a_checkout_found_by_a_later_try_changes_the_version(self):
        """The first answer is lost, and the diner's next try only reads. Nothing is sent again."""
        lost = CheckoutDemoClient(self.cfg)
        with patch.object(lost, 'request', side_effect=lambda *a: (
                CheckoutDemoClient(self.cfg).request(*a), {'transport': 'REQUEST_UNKNOWN', 'retry_after': None})[1]):
            answer = self.start(web=TransportTestClient(self.make_app(client=lost)))
        self.assertEqual(answer[1]['exact_amount']['state'], 'TRY_AGAIN')
        first = self.version()
        self.assertEqual(self.own()['state'], 'READY')
        self.assertEqual([m for m, *_ in self.bridge.calls].count('PUT'), 1)
        found = self.version()
        self.assertGreater(found, first)
        self.assertEqual((self.shown()['exact_amount']['state'], self.version()), ('READY', found))


if __name__ == '__main__':
    unittest.main()
