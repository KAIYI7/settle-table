"""An optional image on a reported reimbursement (.scratch/transfer-screenshot/SPEC.md)."""
from dataclasses import asdict
import os
import sqlite3
import unittest
from unittest import mock

from settletable.authority import (
    TRANSFER_SCREENSHOT_MAX_BYTES, TRANSFER_SCREENSHOTS_PER_SENDER, Authority, AuthorityError,
    CancelTransfer, ConfirmTransfer, DeclineTransfer, RecordTransfer, ReportTransfer, RevokeMembership, RevokeSession,
)
from settletable.notion.exporter import format_compact_meal_blocks, format_full_meal_blocks, format_meal_properties
from test_payment_details import OTHER_PNG, PNG, PaymentDetailsCase, qr
from test_receipt_photo import make_minimal_png

SHOTS = '/api/meals/m1/transfer-screenshots'


class ScreenshotCase(PaymentDetailsCase):
    """D3 owes RM 10 and reports RM 5 to D1. Olivia organizes and is also owed money; D2 owes too."""

    def setUp(self):
        super().setUp()
        self.finalize()
        self.report = self.sent(self.d3, 'D1', 500)

    def apply_as(self, browser, kind, *args, authority=None):
        self.commands += 1
        revision = self.authority.snapshot(self.olivia.guest, 'm1').revision
        return (authority or self.authority).apply(browser.guest, 'm1', kind(f'cmd-{self.commands}', revision, *args))

    def sent(self, browser, receiver, amount, note=None):
        return self.apply_as(browser, ReportTransfer, browser.seat, receiver, amount, note).report_id

    def url(self, report=None):
        return f'{SHOTS}/{report or self.report}'

    def attach(self, browser=None, report=None, image=PNG):
        response = (browser or self.d3).post(self.url(report), qr(image))
        self.assertEqual(response.status, 200, response.json)
        return response.json['transfer_screenshot']

    def listed(self, browser):
        response = self.snapshot(browser)
        self.assertEqual(response.status, 200, response.json)
        return [s['report_id'] for s in response.json['transfer_screenshots']]

    def stored(self):
        return self.authority._db.execute('SELECT report_id FROM transfer_screenshots').fetchall()

    def status_of(self, report=None):
        return self.authority._db.execute('SELECT status FROM pending_transfers WHERE report_id=?',
                                          (report or self.report,)).fetchone()[0]


class WhoCanReadTests(ScreenshotCase):
    def setUp(self):
        super().setUp()
        self.attach()

    def test_the_sender_and_the_receiver_can_open_it(self):
        for browser in (self.d3, self.d1):
            self.assertEqual(self.listed(browser), [self.report])
            response = browser.get(self.url())
            self.assertEqual((response.status, response.body), (200, PNG))
            self.assertEqual(response.headers['Content-Type'], 'image/png')
            self.assertIn('no-store', response.headers['Cache-Control'])
            self.assertEqual(response.headers['X-Content-Type-Options'], 'nosniff')

    def test_the_organizer_and_other_diners_get_nothing(self):
        for browser in (self.olivia, self.d2):
            self.assertEqual(self.listed(browser), [])
            self.assertEqual(browser.get(self.url()).status, 404)

    def test_the_organizer_sees_one_sent_to_them_and_only_that_one(self):
        mine = self.sent(self.d3, 'O', 500)
        self.attach(report=mine, image=OTHER_PNG)
        self.assertEqual(self.listed(self.olivia), [mine])
        self.assertEqual(self.olivia.get(self.url(mine)).body, OTHER_PNG)
        self.assertEqual(self.listed(self.d1), [self.report])
        self.assertEqual(self.d1.get(self.url(mine)).status, 404)

    def test_a_refusal_does_not_say_whether_there_is_an_image(self):
        bare = self.sent(self.d2, 'O', 100)
        answers = [self.d2.get(self.url(self.report)), self.d1.get(self.url(bare)), self.d2.get(self.url(bare)),
                   self.d2.get(self.url('pxfer-0000000000000000')), self.d2.post(self.url(), qr()),
                   self.d1.post(self.url(), qr()), self.olivia.request('DELETE', self.url()),
                   self.olivia.request('DELETE', self.url(bare)), self.d2.post(self.url('nothing'), qr())]
        self.assertEqual(answers[0].error, 'transfer_screenshot_not_found')
        self.assertEqual({(r.status, r.body) for r in answers}, {(404, answers[0].body)})

    def test_nobody_else_can_tell_from_the_snapshot(self):
        with_image = {name: self.snapshot(b).json for name, b in (('O', self.olivia), ('D2', self.d2))}
        self.assertEqual(self.d3.request('DELETE', self.url()).status, 200)
        self.assertEqual({name: self.snapshot(b).json for name, b in (('O', self.olivia), ('D2', self.d2))}, with_image)

    def test_strangers_and_other_meals_get_nothing(self):
        stranger = self.browser()
        self.assertEqual(stranger.get(self.url()).status, 401)
        self.bootstrap(stranger, meal_id='m2')
        self.assertEqual(stranger.get(self.url()).status, 401)
        self.assertEqual(stranger.post(self.url(), qr()).status, 401)
        self.assertEqual(stranger.request('DELETE', self.url()).status, 401)
        self.assertEqual(stranger.get(self.url().replace('/m1/', '/m2/')).status, 404)

    def test_the_same_report_id_in_another_meal_is_kept_apart(self):
        with self.authority._db as db:
            db.execute("INSERT INTO meals SELECT 'm2', state FROM meals WHERE id='m1'")
            db.execute("""INSERT INTO participants (meal_id, id, name, organizer, active)
                SELECT 'm2', id, name, organizer, active FROM participants WHERE meal_id='m1'""")
            db.execute("""INSERT INTO pending_transfers (meal_id, report_id, command_id, sender_id, receiver_id,
                amount_sen, created_at, created_by, status) SELECT 'm2', report_id, command_id, sender_id, receiver_id,
                amount_sen, created_at, created_by, status FROM pending_transfers""")
            db.execute("""INSERT INTO transfer_screenshots
                SELECT 'm2', report_id, 1, image_type, 'other-meal-sha', x'00' FROM transfer_screenshots""")
        self.assertEqual(self.d1.get(self.url()).body, PNG)
        self.assertEqual(self.listed(self.d1), [self.report])
        self.apply_as(self.d1, ConfirmTransfer, self.report)
        self.assertEqual(self.authority._db.execute('SELECT meal_id FROM transfer_screenshots').fetchall(), [('m2',)])

    def test_an_account_seat_works_without_the_guest_cookie(self):
        for browser, email in ((self.d3, 'dee3@example.com'), (self.d1, 'dee1@example.com')):
            browser.register(email)
            self.link_keeping_guest(browser)
            browser.jar.pop('settletable_session')
            self.assertEqual(browser.get(self.url()).body, PNG)  # linking your own seat keeps the image
        self.attach(image=OTHER_PNG)
        self.assertEqual(self.d1.get(self.url()).body, OTHER_PNG)
        self.assertEqual(self.d3.request('DELETE', self.url()).status, 200)
        self.assertEqual(self.listed(self.d1), [])

    def test_notion_export_and_logs_never_contain_it(self):
        snap = asdict(self.authority.snapshot(self.d1.guest, 'm1'))
        version = snap['transfer_screenshots'][0]['version']
        for exported in (format_meal_properties('m1', snap), format_compact_meal_blocks('m1', snap),
                         format_full_meal_blocks('m1', snap)):
            self.assertNotIn(version, repr(exported))
            self.assertNotIn('screenshot', repr(exported).lower())
            without = {**snap, 'transfer_screenshots': ()}
        self.assertEqual(format_full_meal_blocks('m1', snap), format_full_meal_blocks('m1', without))
        self.assertNotIn(version, repr(self.logs))
        self.assertNotIn(qr()['data'][:40], repr(self.logs))


class AnsweringTests(ScreenshotCase):
    """SPEC T5: the image goes with the answer, in the same transaction."""

    def answers(self):
        return ((self.d1, ConfirmTransfer, (), 'confirmed'), (self.d1, DeclineTransfer, ('no',), 'declined'),
                (self.olivia, DeclineTransfer, (None,), 'declined'), (self.d3, CancelTransfer, (), 'cancelled'))

    def test_every_answer_deletes_it_and_leaves_other_images(self):
        for browser, command, extra, status in self.answers():
            with self.subTest(f'{command.__name__} by {browser.seat}'):
                self.tearDown()
                self.setUp()
                browser = getattr(self, {'O': 'olivia', 'D1': 'd1', 'D3': 'd3'}[browser.seat])
                other = self.sent(self.d3, 'O', 500)
                self.attach()
                self.attach(report=other)
                self.apply_as(browser, command, self.report, *extra)
                self.assertEqual(self.status_of(), status)
                self.assertEqual(self.stored(), [(other,)])
                for reader in (self.d1, self.d3):
                    self.assertEqual(reader.get(self.url()).status, 404)
                late = self.d3.post(self.url(), qr())
                self.assertEqual((late.status, late.error), (409, 'invalid_report_status'))
                self.assertEqual(self.d1.post(self.url(), qr()).status, 404)
                self.assertEqual(self.d3.request('DELETE', self.url()).status, 200)
                self.assertEqual(self.stored(), [(other,)])

    def test_a_failure_before_the_commit_keeps_the_report_and_the_image(self):
        self.attach()
        for stage in ('after_state', 'after_result', 'before_commit'):
            def fail(at, stage=stage):
                if at == stage:
                    raise RuntimeError('boom')

            broken = Authority(self.db_path, clock=self.clock, failure_hook=fail)
            self.addCleanup(broken.close)
            for browser, command, extra, _ in self.answers():
                with self.subTest(stage=stage, command=command.__name__), self.assertRaises(AuthorityError) as caught:
                    self.apply_as(browser, command, self.report, *extra, authority=broken)
                self.assertEqual(caught.exception.code, 'storage_error')
                self.assertEqual(self.status_of(), 'pending')
                self.assertEqual(self.d1.get(self.url()).body, PNG)

    def test_a_failure_after_the_commit_leaves_neither(self):
        self.attach()

        def fail(at):
            if at == 'after_commit':
                raise RuntimeError('boom')

        broken = Authority(self.db_path, clock=self.clock, failure_hook=fail)
        self.addCleanup(broken.close)
        with self.assertRaises(AuthorityError) as caught:
            self.apply_as(self.d1, ConfirmTransfer, self.report, authority=broken)
        self.assertEqual(caught.exception.code, 'commit_uncertain')
        self.assertEqual((self.status_of(), self.stored()), ('confirmed', []))

    def test_if_the_image_cannot_be_deleted_the_answer_does_not_go_through(self):
        self.attach()
        with self.authority._db as db:
            db.execute("""CREATE TRIGGER stuck BEFORE DELETE ON transfer_screenshots
                BEGIN SELECT RAISE(ABORT, 'stuck'); END""")
        with self.assertRaises(AuthorityError) as caught:
            self.apply_as(self.d1, ConfirmTransfer, self.report)
        self.assertEqual(caught.exception.code, 'storage_error')
        self.assertEqual((self.status_of(), len(self.stored())), ('pending', 1))
        self.assertEqual(self.authority.snapshot(self.d1.guest, 'm1').transfers, ())

    def test_an_older_app_on_the_same_database_still_deletes_it(self):
        self.attach()
        # An older version only knows the pending_transfers table.
        with sqlite3.connect(self.db_path) as old:
            old.execute("UPDATE pending_transfers SET status='declined', resolved_at=1, resolved_by='D1' WHERE report_id=?",
                        (self.report,))
        old.close()
        self.assertEqual(self.stored(), [])

    def test_recording_the_payment_directly_leaves_the_report_waiting(self):
        self.attach()
        self.do(RecordTransfer, 'D3', 'D1', 500, None, True)
        self.assertEqual((self.status_of(), self.listed(self.d1)), ('pending', [self.report]))
        self.apply_as(self.d1, DeclineTransfer, self.report, None)
        self.assertEqual(self.stored(), [])

    def test_answered_images_do_not_linger_in_the_database_file(self):
        marks = [os.urandom(64) for _ in range(3)]
        self.attach(image=PNG + marks[0] * 2000)
        self.attach(image=PNG + marks[1] * 2000)  # replaced
        other = self.sent(self.d3, 'O', 500)
        self.attach(report=other, image=PNG + marks[2] * 2000)
        self.apply_as(self.d1, ConfirmTransfer, self.report)
        self.d3.request('DELETE', self.url(other))
        self.app.close()
        with sqlite3.connect(self.db_path) as db:
            db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        db.close()
        raw = self.db_path.read_bytes()
        for mark in marks:
            self.assertNotIn(mark, raw)


class SeatTests(ScreenshotCase):
    """SPEC T6: a new person in either seat never sees a picture meant for someone else."""

    def redeem_as(self, seat):
        joiner = self.browser()
        self.assertEqual(self.redeem(joiner, self.invite(self.olivia, seat)).status, 200)
        return joiner

    def join_as(self, seat):
        joiner = self.browser()
        created = joiner.post('/api/meals/m1/join-requests', {'display_name': f'Diner {seat}'}).json
        url = f"/api/meals/m1/join-requests/{created['request_id']}"
        self.assertEqual(self.olivia.post(f'{url}/review', {'action': 'approve'}).status, 200)
        self.assertEqual(joiner.post(f'{url}/claim', {'claim_token': created['claim_token']}).status, 200)
        return joiner

    def recover(self, _seat):
        token = self.olivia.post('/api/meals/m1/organizer-claims', {'claim_ttl': 600}).json['token']
        rightful = self.browser()
        self.assertEqual(rightful.post('/api/meals/m1/organizer-claims/claim', {'claim_token': token}).status, 200)
        return rightful

    def admin_link(self, _seat):
        owner = self.browser()
        owner.register('olivia@example.com')
        account = self.authority._db.execute('SELECT id FROM accounts').fetchone()[0]
        self.authority.admin_link_organizer('m1', account)
        return owner

    def three_images(self):
        """D3 to D1, D3 to Olivia, and D2 to Olivia."""
        self.to_olivia, self.by_d2 = self.sent(self.d3, 'O', 500), self.sent(self.d2, 'O', 400)
        self.attach()
        self.attach(report=self.to_olivia)
        self.attach(self.d2, self.by_d2)

    def test_a_new_holder_of_either_seat_gets_nothing_and_unrelated_images_stay(self):
        cases = [(self.redeem_as, 'D3', ['by_d2']), (self.join_as, 'D3', ['by_d2']),
                 (self.redeem_as, 'D1', ['to_olivia', 'by_d2']), (self.join_as, 'D1', ['to_olivia', 'by_d2']),
                 (self.recover, 'O', ['report']), (self.admin_link, 'O', ['report'])]
        for hand_over, seat, kept in cases:
            with self.subTest(f'{hand_over.__name__} {seat}'):
                self.tearDown()
                self.setUp()
                self.three_images()
                newcomer = hand_over(seat)
                self.assertEqual(self.listed(newcomer), [])
                for report in (self.report, self.to_olivia, self.by_d2):
                    self.assertEqual(newcomer.get(self.url(report)).status, 404)
                self.assertEqual(sorted(r for r, in self.stored()), sorted(getattr(self, name) for name in kept))
                self.assertEqual(self.status_of(), 'pending')

    def test_the_sender_can_add_it_again_for_the_new_receiver(self):
        self.attach()
        newcomer = self.redeem_as('D1')
        self.assertEqual(self.listed(self.d3), [])
        self.attach(image=OTHER_PNG)
        self.assertEqual(newcomer.get(self.url()).body, OTHER_PNG)
        self.assertEqual(self.d1.get(self.url()).status, 401)

    def test_revoking_either_seat_deletes_them(self):
        for command in (RevokeSession, RevokeMembership):
            for seat, kept in (('D3', ['by_d2']), ('D1', ['to_olivia', 'by_d2'])):
                with self.subTest(f'{command.__name__} {seat}'):
                    self.tearDown()
                    self.setUp()
                    self.three_images()
                    self.do(command, seat)
                    self.assertEqual(sorted(r for r, in self.stored()), sorted(getattr(self, name) for name in kept))

    def test_a_failed_hand_over_and_a_rotated_session_keep_it(self):
        self.attach()
        self.assertNotEqual(self.redeem(self.browser(), 'A' * 43).status, 200)
        self.assertEqual(self.d1.post('/api/meals/m1/session/rotate').status, 200)
        self.assertEqual(self.d1.get(self.url()).body, PNG)

    def test_a_hand_over_that_fails_at_the_commit_keeps_it(self):
        self.attach()
        token = self.invite(self.olivia, 'D1')

        def fail(stage):
            if stage == 'before_commit':
                raise RuntimeError('boom')

        broken = Authority(self.db_path, clock=self.clock, failure_hook=fail)
        self.addCleanup(broken.close)
        with self.assertRaises(AuthorityError):
            broken.redeem_invitation(token, 'm1')
        self.assertEqual(self.d1.get(self.url()).body, PNG)


class SavingTests(ScreenshotCase):
    def test_reporting_without_an_image_is_unchanged(self):
        self.assertEqual((self.listed(self.d3), self.stored()), ([], []))
        self.apply_as(self.d1, ConfirmTransfer, self.report)
        self.assertEqual(self.status_of(), 'confirmed')

    def test_it_changes_no_balance_status_or_revision(self):
        before = self.snapshot(self.d1).json
        self.attach()
        after = self.snapshot(self.d1).json
        self.assertEqual({**after, 'transfer_screenshots': []}, before)
        self.assertEqual(len(after['transfer_screenshots']), 1)
        self.assertEqual(set(after['transfer_screenshots'][0]), {'report_id', 'version', 'updated_at'})

    def test_replacing_keeps_one_and_changes_the_version(self):
        first = self.attach()
        second = self.attach(image=OTHER_PNG)
        self.assertNotEqual(first['version'], second['version'])
        self.assertEqual(self.d1.get(self.url()).body, OTHER_PNG)
        self.assertEqual(len(self.stored()), 1)

    def test_removing_twice_is_fine(self):
        self.attach()
        for _ in range(2):
            self.assertEqual(self.d3.request('DELETE', self.url()).status, 200)
        self.assertEqual(self.d1.get(self.url()).status, 404)

    def test_the_stored_command_does_not_hold_it(self):
        self.attach()
        for body, result in self.authority._db.execute('SELECT body, result FROM commands'):
            self.assertNotIn(b'image', bytes(body) + bytes(result))

    def test_bad_images_are_refused_and_change_nothing(self):
        self.attach()
        svg = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
        cases = {
            'too big': (qr(PNG + b'\0' * (TRANSFER_SCREENSHOT_MAX_BYTES - len(PNG) + 1)), 'invalid_image'),
            'svg': (qr(svg, 'image/svg+xml'), 'invalid_image'),
            'html called png': (qr(b'<html>'), 'invalid_image'),
            'pdf': (qr(b'%PDF-1.7', 'application/pdf'), 'invalid_image'),
            'wrong type': (qr(PNG, 'image/jpeg'), 'invalid_image'),
            'too tall': (qr(make_minimal_png(10, 5000)), 'invalid_image'),
            'not base64': ({'content_type': 'image/png', 'data': '%%%'}, 'invalid_image'),
            'empty': ({'content_type': 'image/png', 'data': ''}, 'invalid_image'),
            'extra key': ({**qr(), 'sender_id': 'D2'}, 'invalid_input'),
            'nothing': ({}, 'invalid_input'),
            'keep': ('keep', 'invalid_input'),
            'null': (b'null', 'invalid_input'),
            'list': ([], 'invalid_input'),
        }
        for name, (body, error) in cases.items():
            with self.subTest(name):
                response = self.d3.post(self.url(), body)
                self.assertEqual((response.status, response.error), (400, error))
        self.assertEqual(self.d1.get(self.url()).body, PNG)

    def test_the_largest_image_fits_the_request_limit(self):
        image = PNG + b'\0' * (TRANSFER_SCREENSHOT_MAX_BYTES - len(PNG))
        self.attach(image=image)
        self.assertEqual(self.d1.get(self.url()).body, image)

    def test_many_tiny_reports_cannot_fill_the_disk(self):
        reports = [self.sent(self.d2, 'O', 1) for _ in range(TRANSFER_SCREENSHOTS_PER_SENDER + 1)]
        for report in reports[:-1]:
            self.attach(self.d2, report)
        refused = self.d2.post(self.url(reports[-1]), qr())
        self.assertEqual((refused.status, refused.error), (429, 'resource_limit'))
        self.attach(self.d2, reports[0], OTHER_PNG)  # replacing still works
        self.attach()                                # and so does another sender
        self.apply_as(self.d2, CancelTransfer, reports[0])
        self.attach(self.d2, reports[-1])

    def test_a_meal_has_a_limit_too(self):
        with mock.patch('settletable.authority.TRANSFER_SCREENSHOTS_PER_MEAL', 3):
            self.attach()
            others = [self.sent(self.d2, 'O', 1) for _ in range(3)]
            self.attach(self.d2, others[0])
            self.attach(self.d2, others[1])
            refused = self.d2.post(self.url(others[2]), qr())
            self.assertEqual((refused.status, refused.error), (429, 'resource_limit'))
            self.attach(image=OTHER_PNG)  # replacing still works
            self.apply_as(self.d1, ConfirmTransfer, self.report)
            self.attach(self.d2, others[2])

    def test_cross_site_requests_are_refused(self):
        for headers, error in (({'HTTP_ORIGIN': 'https://evil.example'}, 'origin_mismatch'),
                               ({'HTTP_X_SETTLETABLE_ACTION': ''}, 'missing_action_header')):
            self.assertEqual(self.d3.post(self.url(), qr(), headers=headers).error, error)
        self.assertEqual(self.stored(), [])

    def test_a_failed_save_keeps_the_old_image(self):
        self.attach()

        def fail(stage):
            if stage == 'before_commit':
                raise RuntimeError('boom')

        broken = Authority(self.db_path, clock=self.clock, failure_hook=fail)
        self.addCleanup(broken.close)
        with self.assertRaises(AuthorityError) as caught:
            broken.set_transfer_screenshot(self.d3.guest, 'm1', self.report, (OTHER_PNG, 'image/png'))
        self.assertEqual(caught.exception.code, 'storage_error')
        with self.assertRaises(AuthorityError):
            broken.delete_transfer_screenshot(self.d3.guest, 'm1', self.report)
        self.assertEqual(self.d1.get(self.url()).body, PNG)


class ExistingDatabaseTests(ScreenshotCase):
    def test_a_database_from_before_this_feature_gains_the_table_and_the_trigger(self):
        self.app.close()
        with sqlite3.connect(self.db_path) as db:
            db.execute('DROP TRIGGER delete_resolved_transfer_screenshot')
            db.execute('DROP TABLE transfer_screenshots')
        db.close()
        for browser in (self.olivia, self.d1, self.d2, self.d3):
            browser.app = self.app = self.make_app()
        self.authority = self.app.get_authority()
        self.assertEqual(self.listed(self.d3), [])
        self.attach()
        self.assertEqual(self.listed(self.d1), [self.report])
        self.apply_as(self.d1, ConfirmTransfer, self.report)
        self.assertEqual(self.stored(), [])


if __name__ == '__main__':
    unittest.main()
