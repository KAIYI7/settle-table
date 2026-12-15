"""How to pay someone on the settle-up screen (.scratch/payment-details/SPEC.md)."""
import base64
from dataclasses import asdict
from fractions import Fraction
import json
import sqlite3
import unittest

from settletable.authority import (
    PAYMENT_QR_MAX_BYTES, AssignParticipantQuantity, Authority, AuthorityError, Finalize, Receipt,
    ReceiptItem, RecordContribution, RecordTransfer, ReplaceReceipt, ReverseTransfer, ReviewReceipt,
    RevokeMembership, RevokeSession,
)
from settletable.notion.exporter import format_compact_meal_blocks, format_full_meal_blocks, format_meal_properties
from account_route_support import AccountRouteCase
from test_receipt_photo import make_minimal_png

PAY = '/api/meals/m1/payment-details'
PNG = make_minimal_png(40, 40)
OTHER_PNG = make_minimal_png(60, 60)


def qr(image=PNG, kind='image/png'):
    return {'content_type': kind, 'data': base64.b64encode(image).decode('ascii')}


def details(label=None, account='0123456789', image=None):
    return {'label': label, 'account': account, 'qr': image}


class PaymentDetailsCase(AccountRouteCase):
    """Olivia is owed RM 15 and D1 RM 5. Told to pay: D2 pays Olivia 10; D3 pays Olivia 5 and D1 5."""

    google = False

    def setUp(self):
        super().setUp()
        self.olivia, self.d1, self.d2, self.d3 = (self.browser() for _ in range(4))
        self.bootstrap(self.olivia, diners=('D1', 'D2', 'D3'))
        for seat, browser in (('D1', self.d1), ('D2', self.d2), ('D3', self.d3)):
            self.assertEqual(self.redeem(browser, self.invite(self.olivia, seat)).status, 200)
        self.authority = self.app.get_authority()
        self.commands = 0

    def do(self, kind, *args, financial=False):
        self.commands += 1
        snap = self.authority.snapshot(self.olivia.guest, 'm1')
        basis = (snap.revision, snap.financial_revision) if financial else (snap.revision,)
        return self.authority.apply(self.olivia.guest, 'm1', kind(f'cmd-{self.commands}', *basis, *args))

    def split_bill(self):
        self.do(ReplaceReceipt, Receipt(items=(ReceiptItem('i1', 'Set', Fraction(4), 4000),),
                                        subtotal_sen=4000, total_sen=4000), financial=True)
        for seat in ('O', 'D1', 'D2', 'D3'):
            snap = self.authority.snapshot(self.olivia.guest, 'm1')
            self.commands += 1
            self.authority.apply(self.olivia.guest, 'm1', AssignParticipantQuantity(
                f'cmd-{self.commands}', seat, 'i1', Fraction(1), snap.items[0].item_revision,
                snap.financial_revision))
        self.do(ReviewReceipt, self.authority.snapshot(self.olivia.guest, 'm1').receipt_digest, financial=True)

    def finalize(self):
        self.split_bill()
        self.do(Finalize, financial=True)
        self.do(RecordContribution, 'O', 2500, 'card')
        self.do(RecordContribution, 'D1', 1500, 'cash')

    def seen(self, browser):
        response = self.snapshot(browser)
        self.assertEqual(response.status, 200, response.json)
        return {d['participant_id']: d for d in response.json['payment_details']}

    def qr_status(self, browser, owner):
        return browser.get(f'{PAY}/{owner}/qr').status

    def save(self, browser, **kw):
        response = browser.post(PAY, details(**kw))
        self.assertEqual(response.status, 200, response.json)
        return response.json['payment_details']


class WhoCanReadTests(PaymentDetailsCase):
    def setUp(self):
        super().setUp()
        self.finalize()
        self.save(self.d1, label='Maybank, Dee', account='012-345 6789', image=qr())

    def test_the_person_told_to_pay_sees_the_details_and_the_image(self):
        shown = self.seen(self.d3)
        self.assertEqual(list(shown), ['D1'])
        self.assertEqual((shown['D1']['label'], shown['D1']['account'], shown['D1']['has_qr']),
                         ('Maybank, Dee', '012-345 6789', True))
        response = self.d3.get(f'{PAY}/D1/qr')
        self.assertEqual((response.status, response.body), (200, PNG))
        self.assertEqual(response.headers['Content-Type'], 'image/png')
        self.assertIn('no-store', response.headers['Cache-Control'])
        self.assertEqual(response.headers['X-Content-Type-Options'], 'nosniff')

    def test_someone_who_owes_but_pays_another_person_does_not(self):
        self.assertEqual(self.seen(self.d2), {})
        self.assertEqual(self.qr_status(self.d2, 'D1'), 404)
        self.save(self.olivia, account='olivia')
        self.assertEqual(list(self.seen(self.d2)), ['O'])
        self.assertEqual(sorted(self.seen(self.d3)), ['D1', 'O'])

    def test_the_organizer_gets_no_extra_access(self):
        self.assertEqual(self.seen(self.olivia), {})
        self.assertEqual(self.qr_status(self.olivia, 'D1'), 404)

    def test_the_owner_sees_their_own(self):
        self.assertEqual(list(self.seen(self.d1)), ['D1'])
        self.assertEqual(self.qr_status(self.d1, 'D1'), 200)

    def test_access_ends_when_the_reader_settles_and_returns_if_that_is_reversed(self):
        paid = self.do(RecordTransfer, 'D3', 'O', 1000, None)
        self.assertEqual(self.seen(self.d3), {})
        self.assertEqual(self.qr_status(self.d3, 'D1'), 404)
        self.assertEqual(list(self.seen(self.d2)), ['D1'])  # now D2 is told to pay D1
        self.do(ReverseTransfer, paid.transfer_id, None)
        self.assertEqual((list(self.seen(self.d3)), self.seen(self.d2)), (['D1'], {}))

    def test_access_ends_when_the_person_has_been_paid_back(self):
        self.do(RecordTransfer, 'D2', 'D1', 500, None)
        self.assertEqual(self.seen(self.d3), {})
        self.assertEqual(self.qr_status(self.d3, 'D1'), 404)
        self.assertEqual(list(self.seen(self.d1)), ['D1'])  # still theirs to see and remove

    def test_strangers_and_other_meals_get_nothing(self):
        stranger = self.browser()
        self.assertEqual(stranger.get(f'{PAY}/D1/qr').status, 401)
        self.bootstrap(stranger, meal_id='m2')
        self.assertEqual(stranger.get(f'{PAY}/D1/qr').status, 401)
        self.assertEqual(stranger.post(PAY, details()).status, 401)
        self.assertEqual(stranger.request('DELETE', PAY).status, 401)

    def test_a_refusal_does_not_say_whether_details_exist(self):
        hidden, missing, unknown = (self.olivia.get(f'{PAY}/{who}/qr') for who in ('D1', 'D2', 'nobody'))
        self.assertEqual(hidden.error, 'payment_details_not_found')
        self.assertEqual({(r.status, r.body) for r in (hidden, missing, unknown)}, {(hidden.status, hidden.body)})

    def test_text_without_an_image(self):
        self.save(self.olivia, label=None, account='5551234')
        shown = self.seen(self.d2)
        self.assertFalse(shown['O']['has_qr'])
        self.assertIsNone(shown['O']['qr_version'])
        self.assertEqual(self.qr_status(self.d2, 'O'), 404)

    def test_an_account_seat_works_without_the_guest_cookie(self):
        self.d3.register('dee3@example.com')
        self.link_keeping_guest(self.d3)
        self.d3.jar.pop('settletable_session')
        self.assertEqual(list(self.seen(self.d3)), ['D1'])
        self.assertEqual(self.qr_status(self.d3, 'D1'), 200)

        self.d1.register('dee1@example.com')
        self.link_keeping_guest(self.d1)
        self.d1.jar.pop('settletable_session')
        self.assertEqual(self.save(self.d1, account='999')['participant_id'], 'D1')
        self.assertEqual(self.d1.request('DELETE', PAY).status, 200)
        self.assertEqual(self.seen(self.d1), {})

    def test_notion_export_and_logs_never_contain_them(self):
        self.save(self.olivia, label='Zqbank', account='zqaccount', image=qr())
        snap = asdict(self.authority.snapshot(self.olivia.guest, 'm1'))
        self.assertIn('zqaccount', repr(snap))
        for exported in (format_meal_properties('m1', snap), format_compact_meal_blocks('m1', snap),
                         format_full_meal_blocks('m1', snap)):
            self.assertNotIn('zqaccount', repr(exported))
            self.assertNotIn('Zqbank', repr(exported))
        self.assertNotIn('zqaccount', repr(self.logs))
        self.assertNotIn('Zqbank', repr(self.logs))


class WhoCanWriteTests(PaymentDetailsCase):
    def test_only_after_finalizing(self):
        self.split_bill()
        response = self.olivia.post(PAY, details())
        self.assertEqual((response.status, response.error), (409, 'not_finalized'))

    def test_only_while_owed_money(self):
        self.finalize()
        response = self.d2.post(PAY, details())
        self.assertEqual((response.status, response.error), (400, 'not_a_creditor'))
        self.save(self.d1)
        self.do(RecordTransfer, 'D2', 'D1', 500, None)
        self.assertEqual(self.d1.post(PAY, details(account='new')).error, 'not_a_creditor')
        self.assertEqual(self.d1.request('DELETE', PAY).status, 200)  # removing always works
        self.assertEqual(self.seen(self.d1), {})

    def test_nobody_can_write_for_another_seat(self):
        self.finalize()
        self.save(self.d1, account='dee')
        for extra in ({'participant_id': 'D1'}, {'owner': 'D1'}):
            self.assertEqual(self.olivia.post(PAY, {**details(account='hijack'), **extra}).error, 'invalid_input')
        self.save(self.olivia, account='olivia')
        self.assertEqual(self.olivia.post(f'{PAY}/D1', details(account='hijack')).status, 404)
        self.assertEqual(self.olivia.request('DELETE', f'{PAY}/D1').status, 404)
        self.assertEqual(self.olivia.request('DELETE', PAY).status, 200)
        shown = self.seen(self.d3)
        self.assertEqual({k: v['account'] for k, v in shown.items()}, {'D1': 'dee'})

    def test_cross_site_requests_are_refused(self):
        self.finalize()
        bad = self.olivia.post(PAY, details(), headers={'HTTP_ORIGIN': 'https://evil.example'})
        self.assertEqual(bad.error, 'origin_mismatch')
        bad = self.olivia.post(PAY, details(), headers={'HTTP_X_SETTLETABLE_ACTION': ''})
        self.assertEqual(bad.error, 'missing_action_header')
        bad = self.olivia.request('DELETE', PAY, headers={'HTTP_ORIGIN': 'https://evil.example'})
        self.assertEqual(bad.error, 'origin_mismatch')

    def test_revoking_a_seat_deletes_its_details(self):
        for command in (RevokeSession, RevokeMembership):
            with self.subTest(command.__name__):
                self.tearDown()
                self.setUp()
                self.finalize()
                self.save(self.d1, account='dee', image=qr())
                self.save(self.olivia, account='olivia')
                self.do(command, 'D1')
                self.assertEqual(sorted(self.seen(self.d3)), ['O'])
                self.assertEqual(self.qr_status(self.d3, 'D1'), 404)


class SavingTests(PaymentDetailsCase):
    def setUp(self):
        super().setUp()
        self.finalize()

    def test_the_image_is_kept_replaced_or_removed_with_the_text(self):
        first = self.save(self.d1, account='1', image=qr())
        kept = self.save(self.d1, account='2', image='keep')
        self.assertEqual((kept['account'], kept['has_qr'], kept['qr_version']), ('2', True, first['qr_version']))
        replaced = self.save(self.d1, account='2', image=qr(OTHER_PNG))
        self.assertNotEqual(replaced['qr_version'], first['qr_version'])
        self.assertEqual(self.d3.get(f'{PAY}/D1/qr').body, OTHER_PNG)
        self.assertFalse(self.save(self.d1, account='2', image=None)['has_qr'])
        self.assertEqual(self.qr_status(self.d3, 'D1'), 404)
        self.assertFalse(self.save(self.d1, account='2', image='keep')['has_qr'])  # nothing to keep
        self.assertIsNone(self.save(self.d1, account=None, image=qr())['account'])

    def test_something_to_pay_to_is_required(self):
        for image in (None, 'keep'):
            response = self.d1.post(PAY, details(label='Maybank', account=None, image=image))
            self.assertEqual((response.status, response.error), (400, 'payment_details_empty'))

    def test_text_that_could_mislead_is_refused(self):
        for text in ('', '   ', 'a' * 61, 'one\ntwo', 'tab\there', '123​456', '123‮456', '123⁦456',
                     'a b', '﻿1', 'x\x00', 5, ['1'], {'a': 1}, True):
            with self.subTest(repr(text)):
                self.assertEqual(self.d1.post(PAY, details(account=text)).error, 'invalid_input')
                if text != 'a' * 61:
                    self.assertEqual(self.d1.post(PAY, details(label=text)).error, 'invalid_input')
        self.assertEqual(self.d1.post(PAY, details(label='a' * 81)).error, 'invalid_input')
        self.assertEqual(self.seen(self.d1), {})
        self.assertEqual(self.save(self.d1, label='<b>Siti</b> & 陈', account='a' * 60)['label'], '<b>Siti</b> & 陈')

    def test_bad_images_are_refused_and_change_nothing(self):
        self.save(self.d1, account='1', image=qr())
        huge = PNG + b'\0' * (PAYMENT_QR_MAX_BYTES - len(PNG) + 1)
        svg = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
        cases = {
            'too big': (qr(huge), 'invalid_image'),
            'svg': (qr(svg, 'image/svg+xml'), 'invalid_image'),
            'svg called png': (qr(svg), 'invalid_image'),
            'html called png': (qr(b'<html>'), 'invalid_image'),
            'wrong type': (qr(PNG, 'image/jpeg'), 'invalid_image'),
            'too wide': (qr(make_minimal_png(5000, 10)), 'invalid_image'),
            'not base64': ({'content_type': 'image/png', 'data': '%%%'}, 'invalid_image'),
            'not ascii': ({'content_type': 'image/png', 'data': 'é'}, 'invalid_image'),
            'empty': ({'content_type': 'image/png', 'data': ''}, 'invalid_image'),
            'extra key': ({**qr(), 'url': 'x'}, 'invalid_input'),
            'no data': ({'content_type': 'image/png'}, 'invalid_input'),
            'number': ({'content_type': 'image/png', 'data': 1}, 'invalid_input'),
            'other word': ('drop', 'invalid_input'),
            'list': ([], 'invalid_input'),
        }
        for name, (image, error) in cases.items():
            with self.subTest(name):
                response = self.d1.post(PAY, details(account='2', image=image))
                self.assertEqual((response.status, response.error), (400, error))
        self.assertEqual(self.seen(self.d1)['D1']['account'], '1')
        self.assertEqual(self.d1.get(f'{PAY}/D1/qr').body, PNG)

    def test_the_largest_image_fits_the_request_limit(self):
        image = PNG + b'\0' * (PAYMENT_QR_MAX_BYTES - len(PNG))
        self.save(self.d1, label='a' * 80, account='陈' * 60, image=qr(image))
        self.assertEqual(self.d3.get(f'{PAY}/D1/qr').body, image)

    def test_the_whole_body_is_required(self):
        for body in ({}, [], {'account': '1'}, {'account': '1', 'label': None}):
            self.assertEqual(self.d1.post(PAY, body).error, 'invalid_input')

    def test_removing_twice_is_fine(self):
        self.save(self.d1)
        for _ in range(2):
            self.assertEqual(self.d1.request('DELETE', PAY).status, 200)

    def test_saving_does_not_touch_the_meal_revision(self):
        before = self.snapshot(self.d3).json
        self.save(self.d1, image=qr())
        after = self.snapshot(self.d3).json
        self.assertNotEqual(after['payment_details'], before['payment_details'])
        self.assertEqual(after['revision'], before['revision'])
        self.assertEqual({k: v for k, v in after.items() if k != 'payment_details'},
                         {k: v for k, v in before.items() if k != 'payment_details'})

    def test_a_failed_save_keeps_the_old_details_whole(self):
        self.save(self.d1, account='1', image=qr())

        def fail(stage):
            if stage == 'before_commit':
                raise RuntimeError('boom')

        broken = Authority(self.db_path, clock=self.clock, failure_hook=fail)
        self.addCleanup(broken.close)
        with self.assertRaises(AuthorityError) as caught:
            broken.set_payment_details(self.d1.guest, 'm1', None, '2', (OTHER_PNG, 'image/png'))
        self.assertEqual(caught.exception.code, 'storage_error')
        with self.assertRaises(AuthorityError):
            broken.delete_payment_details(self.d1.guest, 'm1')
        self.assertEqual(self.seen(self.d1)['D1']['account'], '1')
        self.assertEqual(self.d1.get(f'{PAY}/D1/qr').body, PNG)

    def test_removed_numbers_do_not_linger_in_the_database_file(self):
        self.save(self.d1, label='zqlabel', account='zqaccount')
        self.d1.request('DELETE', PAY)
        self.app.close()
        with sqlite3.connect(self.db_path) as db:
            db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        db.close()
        raw = self.db_path.read_bytes()
        self.assertNotIn(b'zqaccount', raw)
        self.assertNotIn(b'zqlabel', raw)


class ExistingDatabaseTests(PaymentDetailsCase):
    def test_a_database_from_before_this_feature_gains_the_table(self):
        self.finalize()
        self.app.close()
        with sqlite3.connect(self.db_path) as db:
            db.execute('DROP TABLE payment_details')
        db.close()
        for browser in (self.olivia, self.d1, self.d2, self.d3):
            browser.app = self.app = self.make_app()
        self.assertEqual(self.seen(self.d3), {})
        self.save(self.d1)
        self.assertEqual(list(self.seen(self.d3)), ['D1'])


if __name__ == '__main__':
    unittest.main()
