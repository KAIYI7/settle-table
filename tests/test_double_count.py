"""One payment must not be counted twice unless someone says it is a separate payment.

Spec: .scratch/no-double-count/SPEC.md. Covers money between diners (transfers) and
restaurant payments (contributions), in both orders, at the same time, and after a failure.
"""
import os
import tempfile
import threading
import unittest
from fractions import Fraction

from settletable.authority import (
    Authority, AuthorityError, CancelTransfer, ConfirmContribution, ConfirmTransfer, DeclineTransfer,
    Finalize, Participant, Receipt, ReceiptItem, RecordContribution, RecordTransfer, ReplaceReceipt,
    ReportContribution, ReportTransfer, ReverseContribution, ReverseTransfer, ReviewReceipt, SetOwnQuantity,
)
from settletable.transport import SettleTableApp, TransportError

MEAL = 'meal-double-count'


class DoubleCountCase(unittest.TestCase):
    """Alice (organizer) ate RM 20, Bob RM 20, Cara RM 20."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.path = os.path.join(folder.name, 'meal.sqlite')
        self.auth = Authority(self.path)
        self.addCleanup(self.auth.close)
        people = (Participant('alice', 'Alice', True), Participant('bob', 'Bob', False),
                  Participant('cara', 'Cara', False))
        sessions = self.auth.bootstrap(MEAL, people).sessions
        self.cred = {name: s.credential for name, s in zip(('alice', 'bob', 'cara'), sessions)}
        self.count = 0
        receipt = Receipt(tuple(ReceiptItem(f'i-{p}', p, Fraction(1), 2000) for p in self.cred), 6000, 6000)
        snap = self.snap()
        self.send('alice', ReplaceReceipt, snap.financial_revision, receipt)
        snap = self.snap()
        for item in snap.items:
            person = item.item_id[2:]
            self.auth.apply(self.cred[person], MEAL, SetOwnQuantity(
                f'claim-{person}', item.item_id, Fraction(1), item.item_revision, snap.financial_revision))
        snap = self.snap()
        self.send('alice', ReviewReceipt, snap.financial_revision, snap.receipt_digest)
        self.send('alice', Finalize, snap.financial_revision)

    def snap(self, who='alice'):
        return self.auth.snapshot(self.cred[who], MEAL)

    def build(self, kind, *args, **kwargs):
        self.count += 1
        return kind(f'cmd-{self.count}', self.snap().revision, *args, **kwargs)

    def send(self, who, kind, *args, **kwargs):
        return self.auth.apply(self.cred[who], MEAL, self.build(kind, *args, **kwargs))

    def refused(self, who, kind, *args, code='possible_double_count', **kwargs):
        before = self.snap()
        with self.assertRaises(AuthorityError) as caught:
            self.send(who, kind, *args, **kwargs)
        self.assertEqual(caught.exception.code, code)
        self.assertEqual(self.snap(), before)  # a refusal changes nothing


class TransferDoubleCount(DoubleCountCase):
    """Alice paid the whole bill, so Bob and Cara each owe her RM 20."""

    def setUp(self):
        super().setUp()
        self.send('alice', RecordContribution, 'alice', 6000)

    def owed(self, who='bob'):
        return next(-b.outstanding_net_balance_sen for b in self.snap().settlement.outstanding_net_balances
                    if b.participant_id == who)

    def test_reported_then_recorded_directly(self):
        report = self.send('bob', ReportTransfer, 'bob', 'alice', 1000).report_id
        self.refused('alice', RecordTransfer, 'bob', 'alice', 1000)
        self.send('alice', ConfirmTransfer, report)
        self.assertEqual(self.owed(), 1000)
        self.refused('alice', RecordTransfer, 'bob', 'alice', 1000)
        self.assertEqual(self.owed(), 1000)

    def test_recorded_directly_then_reported(self):
        self.send('alice', RecordTransfer, 'bob', 'alice', 1000)
        report = self.send('bob', ReportTransfer, 'bob', 'alice', 1000).report_id
        self.refused('alice', ConfirmTransfer, report)
        self.assertEqual(self.owed(), 1000)
        self.send('alice', DeclineTransfer, report)
        self.assertEqual(self.owed(), 1000)

    def test_a_different_amount_is_also_asked_about(self):
        report = self.send('bob', ReportTransfer, 'bob', 'alice', 1000).report_id
        self.refused('alice', RecordTransfer, 'bob', 'alice', 990)
        self.send('alice', ConfirmTransfer, report)
        self.refused('alice', RecordTransfer, 'bob', 'alice', 990)

    def test_the_same_direct_record_twice(self):
        self.send('alice', RecordTransfer, 'bob', 'alice', 1000)
        self.refused('alice', RecordTransfer, 'bob', 'alice', 1000)

    def test_the_same_report_twice(self):
        reports = [self.send('bob', ReportTransfer, 'bob', 'alice', 1000).report_id for _ in range(2)]
        self.send('alice', ConfirmTransfer, reports[0])
        self.refused('alice', ConfirmTransfer, reports[1])

    def test_two_equal_separate_payments_are_both_counted(self):
        report = self.send('bob', ReportTransfer, 'bob', 'alice', 1000).report_id
        self.send('alice', RecordTransfer, 'bob', 'alice', 1000, separate_payment=True)
        self.refused('alice', ConfirmTransfer, report)  # each person who counts money is asked
        self.send('alice', ConfirmTransfer, report, separate_payment=True)
        self.assertEqual(self.owed(), 0)

    def test_an_organizers_own_debt(self):
        # Bob also paid the restaurant in this meal, so the organizer owes him.
        self.send('alice', ReverseContribution, self.snap().contributions[0].contribution_id)
        self.send('alice', RecordContribution, 'bob', 6000)
        report = self.send('alice', ReportTransfer, 'alice', 'bob', 1000).report_id
        self.refused('alice', RecordTransfer, 'alice', 'bob', 1000)
        self.send('alice', RecordTransfer, 'alice', 'bob', 1000, separate_payment=True)
        self.refused('bob', ConfirmTransfer, report)  # the organizer's answer does not speak for Bob
        self.assertEqual(self.owed('alice'), 1000)

    def test_other_people_and_removed_payments_do_not_count(self):
        self.send('cara', ReportTransfer, 'cara', 'alice', 1000)
        self.send('alice', RecordTransfer, 'bob', 'alice', 1000)  # Cara's report is not about Bob
        self.send('alice', ReverseTransfer, self.snap().transfers[0].transfer_id)
        self.send('alice', RecordTransfer, 'bob', 'alice', 1000)  # the reversed one no longer counts
        self.send('alice', ReverseTransfer, self.snap().transfers[1].transfer_id)
        for who, answer in (('bob', CancelTransfer), ('alice', DeclineTransfer)):
            self.send(who, answer, self.send('bob', ReportTransfer, 'bob', 'alice', 1000).report_id)
        self.send('alice', RecordTransfer, 'bob', 'alice', 1000)
        self.assertEqual(self.owed(), 1000)

    def test_paying_two_people_is_not_the_same_payment(self):
        self.send('alice', ReverseContribution, self.snap().contributions[0].contribution_id)
        self.send('alice', RecordContribution, 'alice', 3000)
        self.send('alice', RecordContribution, 'cara', 3000)  # Bob now owes Alice and Cara RM 10 each
        to_cara = self.send('bob', ReportTransfer, 'bob', 'cara', 500).report_id
        self.send('alice', RecordTransfer, 'bob', 'alice', 500)
        self.send('cara', ConfirmTransfer, to_cara)
        self.refused('alice', RecordTransfer, 'bob', 'cara', 500)
        self.assertEqual(self.owed(), 1000)

    def test_the_answer_does_not_lift_any_other_rule(self):
        report = self.send('bob', ReportTransfer, 'bob', 'alice', 2000).report_id
        self.send('alice', RecordTransfer, 'bob', 'alice', 1000, separate_payment=True)
        self.refused('alice', ConfirmTransfer, report, separate_payment=True, code='over_settlement_prohibited')
        self.refused('bob', RecordTransfer, 'bob', 'alice', 1000, separate_payment=True, code='forbidden')
        self.refused('cara', ConfirmTransfer, report, separate_payment=True, code='not_the_recipient')

    def test_a_retry_is_counted_once(self):
        report = self.send('bob', ReportTransfer, 'bob', 'alice', 1000).report_id
        command = self.build(ConfirmTransfer, report)
        first = self.auth.apply(self.cred['alice'], MEAL, command)
        self.assertEqual(self.auth.apply(self.cred['alice'], MEAL, command), first)
        record = self.build(RecordTransfer, 'bob', 'alice', 500, separate_payment=True)
        first = self.auth.apply(self.cred['alice'], MEAL, record)
        self.assertEqual(self.auth.apply(self.cred['alice'], MEAL, record), first)
        self.assertEqual(self.owed(), 500)
        # The same request without the answer is a different request, not a replay.
        changed = RecordTransfer(record.command_id, record.expected_revision, 'bob', 'alice', 500)
        with self.assertRaises(AuthorityError) as caught:
            self.auth.apply(self.cred['alice'], MEAL, changed)
        self.assertEqual(caught.exception.code, 'command_conflict')

    def test_a_request_without_the_answer_is_stored_as_before(self):
        # Requests saved by the older version must still match when they are sent again.
        self.send('alice', RecordTransfer, 'bob', 'alice', 500)
        self.send('alice', RecordTransfer, 'bob', 'alice', 500, separate_payment=True)
        bodies = [row[0] for row in self.auth._db.execute(
            'SELECT body FROM commands WHERE meal_id=? ORDER BY rowid', (MEAL,))][-2:]
        self.assertNotIn(b'separate_payment', bytes(bodies[0]))
        self.assertIn(b'"separate_payment":true', bytes(bodies[1]))

    def test_a_failure_before_saving_leaves_the_report_waiting(self):
        self.send('alice', RecordTransfer, 'bob', 'alice', 1000)
        report = self.send('bob', ReportTransfer, 'bob', 'alice', 1000).report_id
        before = self.snap()
        original = self.auth._hook

        def fail(name):
            if name == 'before_commit':
                raise RuntimeError('injected')
            return original(name)
        self.auth._hook = fail
        with self.assertRaises(AuthorityError) as caught:
            self.send('alice', ConfirmTransfer, report, separate_payment=True)
        self.assertEqual(caught.exception.code, 'storage_error')
        self.auth._hook = original
        self.assertEqual(self.snap(), before)
        self.refused('alice', ConfirmTransfer, report)

    def race(self, jobs):
        """Run (person, command) pairs at once, each on its own database connection."""
        barrier, results = threading.Barrier(len(jobs)), [None] * len(jobs)

        def run(index, who, command):
            other = Authority(self.path)
            try:
                barrier.wait(10)
                other.apply(self.cred[who], MEAL, command)
                results[index] = 'ok'
            except AuthorityError as error:
                results[index] = error.code
            finally:
                other.close()
        threads = [threading.Thread(target=run, args=(i, *job)) for i, job in enumerate(jobs)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        return sorted(results)

    def test_confirm_and_direct_record_at_the_same_time(self):
        for _ in range(5):
            report = self.send('bob', ReportTransfer, 'bob', 'alice', 1000).report_id
            # Even with the answer given, both were made for the same screen, so only one can win.
            self.assertEqual(self.race([
                ('alice', self.build(ConfirmTransfer, report, separate_payment=True)),
                ('alice', self.build(RecordTransfer, 'bob', 'alice', 1000, separate_payment=True)),
            ]), ['ok', 'revision_conflict'])
            self.assertEqual(self.owed(), 1000)
            for transfer in self.snap().transfers:
                if transfer.status == 'confirmed':
                    self.send('alice', ReverseTransfer, transfer.transfer_id)
            for waiting in self.snap().pending_transfers:
                if waiting.status == 'pending':
                    self.send('alice', DeclineTransfer, waiting.report_id)

    def test_report_and_direct_record_at_the_same_time(self):
        for _ in range(5):
            jobs = [('bob', self.build(ReportTransfer, 'bob', 'alice', 1000)),
                    ('alice', self.build(RecordTransfer, 'bob', 'alice', 1000))]
            self.assertEqual(self.race(jobs), ['ok', 'revision_conflict'])
            snap = self.snap()
            waiting = [r for r in snap.pending_transfers if r.status == 'pending']
            counted = [t for t in snap.transfers if t.status == 'confirmed']
            self.assertEqual(len(waiting) + len(counted), 1)
            # The one that lost tries again on the new state, as the page does.
            if waiting:
                self.refused('alice', RecordTransfer, 'bob', 'alice', 1000)
                self.send('alice', DeclineTransfer, waiting[0].report_id)
            else:
                report = self.send('bob', ReportTransfer, 'bob', 'alice', 1000).report_id
                self.refused('alice', ConfirmTransfer, report)
                self.send('alice', DeclineTransfer, report)
                self.send('alice', ReverseTransfer, counted[0].transfer_id)


class RestaurantDoubleCount(DoubleCountCase):
    def funded(self):
        return self.snap().funding.total_contributed_sen

    def test_reported_then_recorded_directly(self):
        report = self.send('bob', ReportContribution, 'bob', 2000, 'cash').report_id
        self.refused('alice', RecordContribution, 'bob', 2000, 'cash')
        self.send('alice', ConfirmContribution, report)
        self.refused('alice', RecordContribution, 'bob', 2000, 'cash')
        self.assertEqual(self.funded(), 2000)

    def test_recorded_directly_then_reported(self):
        self.send('alice', RecordContribution, 'bob', 2000, 'cash')
        report = self.send('bob', ReportContribution, 'bob', 2000, 'cash').report_id
        self.refused('alice', ConfirmContribution, report)
        self.assertEqual(self.funded(), 2000)

    def test_two_equal_separate_payments_are_both_counted(self):
        self.send('alice', RecordContribution, 'bob', 2000, 'cash')
        self.send('alice', RecordContribution, 'bob', 2000, 'cash', separate_payment=True)
        report = self.send('bob', ReportContribution, 'bob', 2000, 'card').report_id
        self.send('alice', ConfirmContribution, report, separate_payment=True)
        self.assertEqual(self.funded(), 6000)

    def test_other_people_and_removed_payments_do_not_count(self):
        self.send('cara', ReportContribution, 'cara', 1000)
        self.send('alice', RecordContribution, 'bob', 1000)
        self.send('alice', ReverseContribution, self.snap().contributions[0].contribution_id)
        self.send('alice', RecordContribution, 'bob', 1000)
        self.assertEqual(self.funded(), 1000)

    def test_the_answer_does_not_lift_the_bill_limit(self):
        self.send('alice', RecordContribution, 'bob', 5000)
        self.refused('alice', RecordContribution, 'bob', 2000, separate_payment=True, code='overpayment_prohibited')


class RequestFormat(unittest.TestCase):
    BODIES = (
        {'kind': 'RecordContribution', 'participant_id': 'bob', 'amount_sen': 100},
        {'kind': 'ConfirmContribution', 'report_id': 'r-1'},
        {'kind': 'RecordTransfer', 'sender_id': 'bob', 'receiver_id': 'alice', 'amount_sen': 100},
        {'kind': 'ConfirmTransfer', 'report_id': 'r-1'},
    )

    def test_only_true_or_false_is_accepted(self):
        for body in self.BODIES:
            body = {**body, 'command_id': 'c-1', 'expected_revision': 1}
            parse = SettleTableApp._build_command
            with self.subTest(body['kind']):
                self.assertIs(parse(None, body).separate_payment, False)
                self.assertIs(parse(None, {**body, 'separate_payment': True}).separate_payment, True)
                for bad in ('true', 1, None, []):
                    with self.assertRaises(TransportError):
                        parse(None, {**body, 'separate_payment': bad})


if __name__ == '__main__':
    unittest.main()
