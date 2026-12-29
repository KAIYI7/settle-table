"""Deletion requests: offline erasure commands (.scratch/data-deletion/SPEC.md)."""
from contextlib import closing
from fractions import Fraction
import hashlib
import io
import os
from pathlib import Path
import re
import sqlite3
import unittest
from unittest import mock

from settletable import admin, erasure
from settletable.authority import (
    AccountCredential, Authority, AuthorityError, ConfirmTransfer, DeclineContribution, DeclineTransfer, Finalize,
    Participant, Receipt, ReceiptItem, RecordContribution, RecordTransfer, ReplaceReceipt, ReportContribution, ReportTransfer,
    ReverseContribution, ReverseTransfer, ReviewReceipt, SetOwnQuantity,
)
from test_account_identity import AccountTestCase
from test_receipt_photo import make_minimal_png

GONE = 'meal-zqtitle'     # the meal under test; the id holds text taken from its title
KEPT = 'meal-other'
# Random ids can contain a short marker by chance, so look for the marked words themselves.
MARKED = re.compile(r'zq(?:title|org|bob|carol|dish|page|ref|issue|client)')


class ErasureCase(AccountTestCase):
    def setUp(self):
        super().setUp()
        self.photos = self.path.parent / 'receipt_photos'
        self.olive = self.register('olive@example.com', name='Zqolive')
        self.bob = self.register('bob@example.com', name='Zqbobaccount')
        self.creds = {meal: self.finalized_meal(meal) for meal in (GONE, KEPT)}
        for email in ('olive@example.com', 'bob@example.com'):
            self.authority.begin_password_reset(email)
        for grant in (self.olive, self.bob):
            for name in ('zqcarolname', 'keptcarolname'):
                self.authority.set_diner_hidden(AccountCredential(grant.token), name, True)
        self.authority.close()  # the CLI works on the file, as on the host

    def finalized_meal(self, meal):
        """A finalized meal with a photo, linked accounts, typed notes and an export."""
        authority = self.authority
        tag = 'zq' if meal == GONE else 'kept'
        boot = authority.bootstrap(meal, (Participant('O', f'{tag}orgname', True), Participant('D1', f'{tag}bobname'),
                                          Participant('D2', f'{tag}carolname')),
                                   account=AccountCredential(self.olive.token))
        org, bob, carol = (s.credential for s in boot.sessions)
        authority.bind_meal_membership(AccountCredential(self.bob.token), bob, meal)
        authority.create_join_request(meal, f'{tag}carolname')
        authority.store_receipt_photo(org, meal, make_minimal_png(12 if meal == GONE else 14), 'image/png', 10, 10)

        counter = iter(range(1000))

        def do(cred, kind, *args):
            snap = authority.snapshot(org, meal)
            return authority.apply(cred, meal, kind(f'cmd-{next(counter)}', snap.revision, *args))

        snap = authority.snapshot(org, meal)
        receipt = Receipt(items=(ReceiptItem('i1', f'{tag}dish', Fraction(1), 3000),
                                 ReceiptItem('i2', 'soup', Fraction(1), 7000)), subtotal_sen=10000, total_sen=10000)
        do(org, ReplaceReceipt, snap.financial_revision, receipt)
        snap = authority.snapshot(org, meal)
        revisions = {i.item_id: i.item_revision for i in snap.items}
        authority.apply(bob, meal, SetOwnQuantity('claim-1', 'i1', Fraction(1), revisions['i1'],
                                                  snap.financial_revision))
        authority.apply(carol, meal, SetOwnQuantity('claim-2', 'i2', Fraction(1), revisions['i2'],
                                                    snap.financial_revision))
        snap = authority.snapshot(org, meal)
        do(org, ReviewReceipt, snap.financial_revision, snap.receipt_digest)
        do(org, Finalize, snap.financial_revision)

        first = do(org, RecordContribution, 'O', 2000, 'cash')
        do(org, ReverseContribution, first.contribution_id, f'{tag}orgreason')
        do(org, RecordContribution, 'O', 9000, 'card')
        rejected = do(bob, ReportContribution, 'D1', 500, 'cash')
        do(org, DeclineContribution, rejected.report_id, f'{tag}orgdecline')
        reported = do(bob, ReportTransfer, 'D1', 'O', 1000, f'{tag}bobnote')
        do(org, ConfirmTransfer, reported.report_id)
        sent = do(org, RecordTransfer, 'D2', 'O', 700, f'{tag}orgnote')
        do(org, ReverseTransfer, sent.transfer_id, f'{tag}orgreverse')
        refused = do(carol, ReportTransfer, 'D2', 'O', 600, f'{tag}carolnote')
        do(org, DeclineTransfer, refused.report_id, f'{tag}orgrefusal')
        waiting = do(carol, ReportTransfer, 'D2', 'O', 100, None)
        authority.set_transfer_screenshot(carol, meal, waiting.report_id,
                                          (make_minimal_png(18, 18) + f'{tag}carolshot'.encode() * 40, 'image/png'))

        authority.set_payment_details(org, meal, 'O', f'{tag}orgbank', f'{tag}orgaccount',
                                      (make_minimal_png(16, 16), 'image/png'))

        revision = authority.snapshot(org, meal).revision
        authority.record_notion_export_completed(meal, revision, f'{tag}page', f'https://notion.so/{tag}page', 'd')
        with authority._db as db:
            db.execute('UPDATE notion_exports SET public_url=? WHERE meal_id=?',
                       (f'https://{tag}public.notion.site/x', meal))
        authority.record_notion_export_in_progress(meal, revision + 1, 'd')
        authority.issue_organizer_recovery(org, meal)
        return {'O': org, 'D1': bob, 'D2': carol}

    # --- helpers ---

    def run_cli(self, command, *argv):
        out, err = io.StringIO(), io.StringIO()
        code = admin.main([command, '--db', str(self.path), *map(str, argv)], out=out, err=err)
        return code, out.getvalue(), err.getvalue()

    def code_for(self, command, *argv):
        status, out, err = self.run_cli(command, *argv)
        self.assertEqual((status, err), (0, ''), out)
        self.assertIn('Dry run; nothing changed', out)
        return re.search(r'--confirm ([0-9a-f]{8})', out)[1]

    def apply(self, command, *argv):
        return self.run_cli(command, *argv, '--confirm', self.code_for(command, *argv))

    def dump(self, only=None):
        """Every row of every table, optionally only those that mention ``only``."""
        rows = {}
        with self.db() as db:
            for (table,) in db.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                       "AND name NOT LIKE 'sqlite_%'").fetchall():
                found = sorted(map(repr, db.execute(f'SELECT * FROM "{table}"')))
                rows[table] = [r for r in found if only is None or only in r]
        return rows

    def triggers(self):
        with self.db() as db:
            return db.execute("SELECT name, sql FROM sqlite_master WHERE type='trigger' ORDER BY name").fetchall()

    def raw_bytes(self):
        return b''.join(p.read_bytes() for p in (self.path, Path(f'{self.path}-wal')) if p.exists()).lower()

    def photo_names(self):
        return sorted(p.name for p in self.photos.iterdir())

    def hidden(self, grant):
        """(names shown as hidden, digests stored) for one account."""
        authority = self.open()
        listed = authority.list_recent_diners(AccountCredential(grant.token)).hidden
        authority.close()
        return sorted(listed), len(self.dump(grant.account_id)['account_hidden_diners'])

    def events(self):
        with self.db() as db:
            return db.execute("SELECT event, account_id, meal_id, participant_id, detail FROM account_audit_events "
                              "WHERE detail='cli' ORDER BY id").fetchall()


class FixtureTests(ErasureCase):
    def test_fixture_fills_every_table_the_commands_must_clear(self):
        # If this fails after adding a table, extend the fixture so the checks below cover it.
        with self.db() as db:
            empty = [t for (t,) in db.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                              "AND name NOT LIKE 'sqlite_%' ORDER BY name").fetchall()
                     if not db.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]]
        self.assertEqual(empty, ['account_login_throttle', 'checkout_demo_offsets', 'checkout_demos', 'invitations',
                                 'participant_lifecycle', 'payment_simulation_events', 'payment_simulations',
                                 'payment_watches'])
        raw = self.raw_bytes()
        for text in (b'zqorgname', b'zqbobnote', b'zqorgreason', b'zqcarolname', b'zqdish', b'zqpage', b'zqtitle'):
            self.assertIn(text, raw)


class DeleteMealTests(ErasureCase):
    def test_dry_run_changes_nothing_and_lists_what_goes(self):
        before, photos = self.dump(), self.photo_names()
        status, out, err = self.run_cli('delete-meal', '--meal', GONE)
        self.assertEqual((status, err), (0, ''))
        self.assertIn("Person:  O ('zqorgname') organizer", out)
        self.assertIn('export completed: https://notion.so/zqpage and https://', out)
        self.assertIn('export in_progress: no link recorded', out)
        self.assertIn('Seats linked to an account: 2', out)
        self.assertIn('peer_transfers: 2', out)
        self.assertNotIn('zqbobnote', out)
        self.assertEqual((self.dump(), self.photo_names()), (before, photos))

    def test_confirm_erases_every_trace_and_leaves_the_other_meal_alone(self):
        # Rows for the less used features, so every table with a meal_id is exercised.
        with self.db() as db:
            db.execute("INSERT INTO checkout_demos (meal_id,attempt,finalize_actor_id,finalize_command_id,sender_id,"
                       "receiver_id,amount_sen,reference,initiated_by,created_at,state) "
                       "VALUES (?,1,'O','c','D1','O',5,'zqref','O',1,'OBSERVED')", (GONE,))
            db.execute('INSERT INTO checkout_demo_offsets VALUES (?,1,3)', (GONE,))
            db.execute("INSERT INTO payment_watches (meal_id,amount_sen,round,receiver_id,reference,asked_at,state) "
                       "VALUES (?,5,1,'O','zqwatch',1,'ASKED')", (GONE,))
            db.execute("INSERT INTO participant_lifecycle VALUES (?,'D2',2)", (GONE,))
            db.execute("INSERT INTO invitations VALUES (x'01',?,'D2','O','zqissue',1,2,0,0,1)", (GONE,))
            db.execute("INSERT INTO payment_simulations (integration_id,meal_id,finalize_actor_id,finalize_command_id,"
                       "participant_id,purpose_version,client_reference,basis,outcome) "
                       "VALUES ('i',?,'O','c','D1','v','zqclient',x'00','x')", (GONE,))
            db.commit()
        other, triggers = self.dump(KEPT), self.triggers()
        audit_rows = len(self.dump()['account_audit_events'])
        status, out, err = self.apply('delete-meal', '--meal', GONE)
        self.assertEqual((status, err), (0, ''), out)
        self.assertIn('Done.', out)
        for table, rows in self.dump().items():
            for row in rows:
                if table in ('accounts', 'account_identities'):
                    continue  # the people's accounts stay
                self.assertIsNone(MARKED.search(row.lower()), table)
        self.assertEqual(self.dump(KEPT), other)
        self.assertEqual(self.triggers(), triggers)
        self.assertEqual(len([p for p in self.photo_names() if p.startswith(KEPT)]), 1)
        self.assertEqual([p for p in self.photo_names() if p.startswith(GONE)], [])
        self.assertEqual(self.events(), [('admin_deleted_meal', None, None, None, 'cli')])
        self.assertEqual(len(self.dump()['account_audit_events']), audit_rows + 1)  # cleared, not deleted
        # Nothing may linger in free pages or the write-ahead log.
        raw = self.raw_bytes()
        for text in (b'zqorgname', b'zqbobnote', b'zqorgreason', b'zqorgdecline', b'zqorgreverse', b'zqcarolname',
                     b'zqcarolnote', b'zqorgrefusal',
                     b'zqdish', b'zqpage', b'zqtitle'):
            self.assertNotIn(text, raw)
        self.assertEqual(self.run_cli('delete-meal', '--meal', GONE)[0], 1)

    def add_payment_events(self):
        """A simulated payment in each meal, with callbacks for both and for a payment of neither."""
        with self.db() as db:
            for meal, payment in ((GONE, 'pay-zqbob'), (KEPT, 'pay-other'), (GONE, None)):
                db.execute("INSERT INTO payment_simulations (integration_id,meal_id,finalize_actor_id,"
                           "finalize_command_id,participant_id,purpose_version,client_reference,basis,outcome,payment_id) "
                           "VALUES ('i',?,'O','c',?,'v',?,x'00','x',?)",
                           (meal, 'D1' if payment else 'D2', f'{meal}-{payment}', payment))
            for number, payment in enumerate(('pay-zqbob', 'pay-zqbob', 'pay-other', 'pay-nobody', None)):
                db.execute("INSERT INTO payment_simulation_events VALUES ('m',?,'payment.authorized',?,'AUTHORIZED',"
                           "5,'MYR','2026-12-23T00:00:00Z',1,'d')", (f'event-{number}', payment))
            db.commit()

    def event_ids(self):
        with self.db() as db:
            return [row[0] for row in db.execute('SELECT event_id FROM payment_simulation_events ORDER BY event_id')]

    def test_payment_callbacks_of_the_meal_go_and_others_stay(self):
        self.add_payment_events()
        dry = self.run_cli('delete-meal', '--meal', GONE)[1]
        self.assertIn('payment_simulation_events: 2', dry)
        self.assertEqual(len(self.event_ids()), 5)
        status, out, err = self.apply('delete-meal', '--meal', GONE)
        self.assertEqual((status, err), (0, ''), out)
        self.assertEqual(self.event_ids(), ['event-2', 'event-3', 'event-4'])
        self.assertNotIn(b'pay-zqbob', self.raw_bytes())

    def test_a_new_payment_callback_makes_the_code_stale(self):
        self.add_payment_events()
        code = self.code_for('delete-meal', '--meal', GONE)
        with self.db() as db:
            db.execute("UPDATE payment_simulation_events SET payment_id='pay-zqbob' WHERE event_id='event-3'")
            db.commit()
        self.assertIn('plan_changed', self.run_cli('delete-meal', '--meal', GONE, '--confirm', code)[2])
        self.assertEqual(len(self.event_ids()), 5)

    def test_a_database_from_before_payment_callbacks(self):
        with self.db() as db:
            db.execute('DROP TABLE payment_simulation_events')
            db.commit()
        self.assertEqual(self.apply('delete-meal', '--meal', GONE)[0], 0)

    def test_ledger_rows_still_cannot_be_deleted_by_the_app(self):
        self.apply('delete-meal', '--meal', GONE)
        with self.db() as db:
            for table in ('payer_contributions', 'peer_transfers', 'pending_contributions', 'pending_transfers'):
                with self.subTest(table=table), self.assertRaisesRegex(sqlite3.Error, 'cannot be deleted'):
                    db.execute(f'DELETE FROM {table}')

    def test_code_must_match_the_current_plan(self):
        before = self.dump()
        self.assertIn('plan_changed', self.run_cli('delete-meal', '--meal', GONE, '--confirm', '00000000')[2])
        self.assertIn('plan_changed', self.run_cli('delete-meal', '--meal', GONE, '--confirm', '')[2])
        other = self.code_for('delete-meal', '--meal', KEPT)
        self.assertIn('plan_changed', self.run_cli('delete-meal', '--meal', GONE, '--confirm', other)[2])
        self.assertEqual(self.dump(), before)
        stale = self.code_for('delete-meal', '--meal', GONE)
        authority = self.open()
        authority.issue_organizer_recovery(self.creds[GONE]['O'], GONE)
        authority.close()
        self.assertIn('plan_changed', self.run_cli('delete-meal', '--meal', GONE, '--confirm', stale)[2])
        self.assertEqual(len(self.photo_names()), 2)

    def test_leftover_files_go_but_unrelated_files_stay(self):
        stay = ['notes.txt', f'{GONE}.png', f'{GONE}_extra_0123456789abcdef.png', f'x{GONE}_0123456789abcdef.png']
        go = [f'{GONE}_0123456789abcdef.jpg', f'{GONE}_0123456789abcdef_01234567.tmp']
        for name in stay + go:
            (self.photos / name).write_bytes(b'x')
        kept = [p for p in self.photo_names() if p.startswith(KEPT)]
        self.assertEqual(self.apply('delete-meal', '--meal', GONE)[0], 0)
        self.assertEqual(self.photo_names(), sorted(stay + kept))

    def store_photos(self, *meals):
        authority = self.open()
        for meal, width in meals:
            boot = authority.bootstrap(meal, (Participant('O', 'Org', True),))
            authority.store_receipt_photo(boot.sessions[0].credential, meal, make_minimal_png(width), 'image/png', 9, 9)
        authority.close()
        with self.db() as db:
            return dict(db.execute('SELECT meal_id, filename FROM receipt_photos'))

    def test_photo_of_a_meal_sharing_the_file_prefix_stays(self):
        # "a.b" and "a_b" both store photos as a_b_<hash>.
        files = self.store_photos(('a.b', 20), ('a_b', 22))
        unclear = 'a_b_0123456789abcdef.png'  # could be either meal's
        (self.photos / unclear).write_bytes(b'x')
        self.assertEqual(self.apply('delete-meal', '--meal', 'a.b')[0], 0)
        self.assertNotIn(files['a.b'], self.photo_names())
        self.assertIn(files['a_b'], self.photo_names())
        self.assertIn(unclear, self.photo_names())

    def test_photo_file_recorded_by_two_meals_stays(self):
        files = self.store_photos(('a.b', 20), ('a_b', 20))
        self.assertEqual(files['a.b'], files['a_b'])
        self.assertEqual(self.apply('delete-meal', '--meal', 'a.b')[0], 0)
        self.assertIn(files['a_b'], self.photo_names())

    def test_delete_photo_keeps_a_file_another_meal_records(self):
        files = self.store_photos(('a.b', 20), ('a_b', 20))
        self.assertIn('Another meal uses the same photo', self.run_cli('delete-photo', '--meal', 'a.b')[1])
        self.assertEqual(self.apply('delete-photo', '--meal', 'a.b')[0], 0)
        self.assertIn(files['a_b'], self.photo_names())
        self.assertIn('no_photo', self.run_cli('delete-photo', '--meal', 'a.b')[2])

    def test_recorded_filename_cannot_leave_the_folder(self):
        outside = self.path.parent / 'outside.png'
        outside.write_bytes(b'x')
        with self.db() as db:
            db.execute("UPDATE receipt_photos SET filename='../outside.png' WHERE meal_id=?", (GONE,))
            db.commit()
        status, _, err = self.run_cli('delete-meal', '--meal', GONE, '--photo-missing-ok')
        self.assertEqual(status, 1)
        self.assertIn('storage_error', err)
        self.assertTrue(outside.exists())

    def test_linked_file_is_not_followed(self):
        link = self.photos / f'{GONE}_0123456789abcdef.png'
        target = self.path.parent / 'target.png'
        target.write_bytes(b'x')
        try:
            os.symlink(target.resolve(), link)
        except OSError:
            self.skipTest('this account cannot create symbolic links')
        self.assertEqual(self.apply('delete-meal', '--meal', GONE)[0], 0)
        self.assertTrue(target.exists() and link.is_symlink())

    def test_missing_photo_is_refused_unless_acknowledged(self):
        elsewhere = self.path.parent / 'empty'
        elsewhere.mkdir()
        before = self.dump()
        status, _, err = self.run_cli('delete-meal', '--meal', GONE, '--photos', elsewhere)
        self.assertEqual(status, 1)
        self.assertIn('Check --photos', err)
        self.assertEqual(self.dump(), before)
        next(self.photos.glob(f'{GONE}_*')).unlink()
        self.assertEqual(self.apply('delete-meal', '--meal', GONE, '--photo-missing-ok')[0], 0)

    def test_environment_photo_folder_is_ignored(self):
        with mock.patch.dict('os.environ', {'SETTLETABLE_STORAGE_DIR': str(self.path.parent / 'live')}):
            _, out, _ = self.run_cli('delete-meal', '--meal', GONE)
        self.assertIn(f'in {self.photos}', out)

    def test_failure_at_any_stage_keeps_the_whole_meal(self):
        code = self.code_for('delete-meal', '--meal', GONE)
        before, triggers, photos = self.dump(), self.triggers(), self.photo_names()

        def plan_of(db):
            return erasure.plan_meal(db, self.photos, GONE)

        def fail(wanted):
            def hook(stage):
                if stage == wanted:
                    raise RuntimeError('injected')
            return hook

        def erase(apply=erasure.delete_meal_rows, hook=None):
            erasure.erase(self.path, plan_of, apply, code, photo_dir=self.photos, hook=hook)

        with self.assertRaises(RuntimeError):
            erase(hook=fail('before_files'))
        self.assertEqual((self.dump(), self.triggers(), self.photo_names()), (before, triggers, photos))

        # A change to the triggers or a broken link must stop the commit, photo untouched.
        def extra_trigger(db, plan):
            erasure.delete_meal_rows(db, plan)
            db.execute('CREATE TRIGGER surprise BEFORE DELETE ON meals BEGIN SELECT 1; END')

        def orphan(db, plan):
            erasure.delete_meal_rows(db, plan)
            db.execute("INSERT INTO participants VALUES ('no-such-meal','X','x',0,1)")

        for apply in (extra_trigger, orphan):
            with self.subTest(apply=apply.__name__):
                self.assertCode('storage_error', erase, apply)
                self.assertEqual((self.dump(), self.triggers(), self.photo_names()), (before, triggers, photos))

        # After the photo is gone the meal is still whole, and the message says how to finish.
        self.assertCode('photo_gone_meal_kept', erase, hook=fail('before_commit'))
        self.assertEqual((self.dump(), self.triggers()), (before, triggers))
        self.assertIn('--photo-missing-ok', admin._REFUSALS['photo_gone_meal_kept'])
        self.assertEqual(self.run_cli('delete-meal', '--meal', GONE)[0], 1)
        self.assertEqual(self.apply('delete-meal', '--meal', GONE, '--photo-missing-ok')[0], 0)

    def test_commit_with_an_unknown_outcome_says_so(self):
        code = self.code_for('delete-meal', '--meal', GONE)
        real = erasure._open

        class LostReply:
            """Commits, then reports a failure, like a reply that never arrived."""
            def __init__(self, db):
                self._db = db

            def __getattr__(self, name):
                return getattr(self._db, name)

            def execute(self, sql, *args):
                result = self._db.execute(sql, *args)
                if sql == 'COMMIT':
                    raise sqlite3.OperationalError('disk I/O error')
                return result

        with mock.patch.object(erasure, '_open', lambda path: LostReply(real(path))):
            status, _, err = self.run_cli('delete-meal', '--meal', GONE, '--confirm', code)
        self.assertEqual(status, 1)
        self.assertIn('erase_uncertain', err)
        self.assertIn('compact', err)
        self.assertEqual(self.run_cli('compact')[0], 0)
        self.assertNotIn(b'zqorgname', self.raw_bytes())

    def test_write_lock_is_held_while_planning(self):
        def plan_of(db):
            with closing(sqlite3.connect(self.path, timeout=0, isolation_level=None)) as other:
                with self.assertRaises(sqlite3.OperationalError):
                    other.execute('BEGIN IMMEDIATE')
            return erasure.plan_meal(db, self.photos, GONE)

        self.assertCode('plan_changed', erasure.erase, self.path, plan_of, erasure.delete_meal_rows, 'no')

    def test_connection_leaves_no_copies_behind(self):
        with closing(erasure._open(self.path)) as db:
            self.assertEqual(db.execute('PRAGMA secure_delete').fetchone()[0], 1)
            self.assertEqual(db.execute('PRAGMA temp_store').fetchone()[0], 2)
            self.assertEqual(db.execute('PRAGMA foreign_keys').fetchone()[0], 1)

    def test_code_belongs_to_one_database_and_photo_folder(self):
        copy = self.path.parent / 'copy'
        copy.mkdir()
        with self.db() as db, closing(sqlite3.connect(copy / 'accounts.sqlite')) as target:
            db.backup(target)
        for photo in self.photos.iterdir():
            (copy / 'receipt_photos').mkdir(exist_ok=True)
            (copy / 'receipt_photos' / photo.name).write_bytes(photo.read_bytes())
        out = io.StringIO()
        admin.main(['delete-meal', '--db', str(copy / 'accounts.sqlite'), '--meal', GONE], out, out)
        from_copy = re.search(r'--confirm ([0-9a-f]{8})', out.getvalue())[1]
        from_folder = self.code_for('delete-meal', '--meal', GONE, '--photos', copy / 'receipt_photos')
        for code in (from_copy, from_folder):
            self.assertIn('plan_changed', self.run_cli('delete-meal', '--meal', GONE, '--confirm', code)[2])

    def test_recorded_photo_goes_last_and_only_its_loss_is_reported(self):
        leftover = f'{GONE}_ffffffffffffffff.png'  # sorts after the recorded name
        (self.photos / leftover).write_bytes(b'x')
        recorded = next(p for p in self.photo_names() if p.startswith(GONE) and p != leftover)
        code = self.code_for('delete-photo', '--meal', GONE)
        real, removed = Path.unlink, []

        def unlink(path, missing_ok=False):
            if path.name == recorded:
                raise PermissionError('in use')
            removed.append(path.name)
            real(path, missing_ok=missing_ok)

        with mock.patch.object(Path, 'unlink', unlink):
            status, _, err = self.run_cli('delete-photo', '--meal', GONE, '--confirm', code)
        self.assertEqual((status, removed), (1, [leftover]))
        self.assertIn('photo_delete_failed', err)
        self.assertIn(recorded, self.photo_names())

        # Losing only a leftover file does not break backups, so it is not reported as a lost photo.
        (self.photos / leftover).write_bytes(b'x')
        with self.db() as db:
            db.execute('DELETE FROM receipt_photos WHERE meal_id=?', (GONE,))
            db.commit()
        (self.photos / recorded).unlink()
        plan_of = lambda db: erasure.plan_photo(db, self.photos, GONE)  # noqa: E731
        code = self.code_for('delete-photo', '--meal', GONE)

        def hook(stage):
            if stage == 'before_commit':
                raise RuntimeError('injected')

        with self.assertRaises(RuntimeError):
            erasure.erase(self.path, plan_of, erasure.delete_photo_row, code, photo_dir=self.photos, hook=hook)

    def test_undeletable_photo_keeps_the_meal(self):
        code = self.code_for('delete-meal', '--meal', GONE)
        before = self.dump()
        with mock.patch.object(Path, 'unlink', side_effect=PermissionError('in use')):
            status, _, err = self.run_cli('delete-meal', '--meal', GONE, '--confirm', code)
        self.assertEqual(status, 1)
        self.assertIn('photo_delete_failed', err)
        self.assertEqual(self.dump(), before)

    def test_app_can_stay_open_during_the_deletion(self):
        app = self.open()
        self.assertEqual(app.snapshot(self.creds[KEPT]['O'], KEPT).meal_id, KEPT)
        self.assertEqual(app.snapshot(self.creds[GONE]['O'], GONE).meal_id, GONE)
        self.assertEqual(self.apply('delete-meal', '--meal', GONE)[0], 0)
        self.assertCode('invalid_session', app.snapshot, self.creds[GONE]['O'], GONE)
        snap = app.snapshot(self.creds[KEPT]['O'], KEPT)
        app.apply(self.creds[KEPT]['O'], KEPT, RecordContribution('after', snap.revision, 'O', 100, 'cash', separate_payment=True))

    def test_busy_database_is_reported_and_unchanged(self):
        code = self.code_for('delete-meal', '--meal', GONE)
        with closing(sqlite3.connect(self.path, isolation_level=None)) as blocker:
            blocker.execute('BEGIN IMMEDIATE')
            real = sqlite3.connect
            with mock.patch.object(erasure.sqlite3, 'connect',
                                   side_effect=lambda *a, **k: real(*a, **{**k, 'timeout': 0})):
                status, _, err = self.run_cli('delete-meal', '--meal', GONE, '--confirm', code)
            blocker.execute('ROLLBACK')
        self.assertEqual(status, 1)
        self.assertIn('busy', err)
        self.assertEqual(self.run_cli('delete-meal', '--meal', GONE, '--confirm', code)[0], 0)

    def test_open_reader_leaves_a_compact_to_run_later(self):
        code = self.code_for('delete-meal', '--meal', GONE)
        with closing(sqlite3.connect(self.path, isolation_level=None)) as reader:
            reader.execute('BEGIN')
            reader.execute('SELECT COUNT(*) FROM meals').fetchone()
            real = sqlite3.connect
            with mock.patch.object(erasure.sqlite3, 'connect',
                                   side_effect=lambda *a, **k: real(*a, **{**k, 'timeout': 0})):
                status, out, err = self.run_cli('delete-meal', '--meal', GONE, '--confirm', code)
            self.assertEqual((status, err), (admin.INCOMPLETE, ''))
            self.assertIn('Run the compact command', out)
            reader.execute('ROLLBACK')
        self.assertEqual(self.run_cli('compact')[0], 0)
        self.assertNotIn(b'zqorgname', self.raw_bytes())


class HiddenDinerTests(ErasureCase):
    """SPEC recent-diners H3: a hidden name goes with the last meal that shows it."""

    def test_remove_diner_forgets_the_hidden_name_for_every_linked_account(self):
        with self.db() as db:  # an unlinked account may have hidden the name while it was linked
            db.execute('UPDATE account_meal_memberships SET revoked=1 WHERE account_id=? AND meal_id=?',
                       (self.bob.account_id, GONE))
            db.commit()
        self.assertEqual(self.hidden(self.olive), (['keptcarolname', 'zqcarolname'], 2))
        self.assertEqual(self.apply('remove-diner', '--meal', GONE, '--diner', 'D2')[0], 0)
        self.assertEqual(self.hidden(self.olive), (['keptcarolname'], 1))
        self.assertEqual(self.hidden(self.bob), (['keptcarolname'], 1))
        app = self.open()
        self.assertEqual(sorted(app.list_recent_diners(AccountCredential(self.olive.token)).names),
                         ['keptbobname', 'zqbobname'])

    def test_an_account_that_lost_its_seat_to_someone_else(self):
        app = self.open()
        newcomer = app.register_password_account('new@example.com', 'correct horse battery', 'New')
        with app._db as db:  # as after a revoke and a new invitation
            db.execute('UPDATE account_meal_memberships SET revoked=1 WHERE account_id=? AND meal_id=?',
                       (self.bob.account_id, GONE))
        app.bind_meal_membership(AccountCredential(newcomer.token), self.creds[GONE]['D1'], GONE)
        self.assertEqual(len(self.dump(self.bob.account_id)['account_meal_memberships']), 1)  # nothing leads to GONE
        self.assertEqual(self.apply('remove-diner', '--meal', GONE, '--diner', 'D2')[0], 0)
        self.assertEqual(self.hidden(self.bob), (['keptcarolname'], 1))

    def test_a_name_only_in_an_older_meal_stays_hidden(self):
        with self.db() as db:  # a hundred newer meals, so the kept one is no longer among the newest
            for i in range(100):
                db.execute('INSERT INTO meals SELECT ?, state FROM meals WHERE id=?', (f'n{i}', KEPT))
                db.execute("INSERT INTO participants VALUES (?,'O','x',1,1)", (f'n{i}',))
                db.execute("INSERT INTO account_meal_memberships VALUES (?,?,'O',9e11,'creator',0)",
                           (self.olive.account_id, f'n{i}'))
            db.commit()
        self.assertEqual(self.apply('remove-diner', '--meal', GONE, '--diner', 'D2')[0], 0)
        self.assertEqual(self.hidden(self.olive), ([], 1))

    def test_delete_meal_forgets_them_too(self):
        self.assertEqual(self.apply('delete-meal', '--meal', GONE)[0], 0)
        self.assertEqual(self.hidden(self.olive), (['keptcarolname'], 1))
        self.assertEqual(self.hidden(self.bob), (['keptcarolname'], 1))

    def test_a_name_another_meal_still_has_stays_hidden(self):
        with self.db() as db:
            db.execute("UPDATE participants SET name='ZQCarolName' WHERE meal_id=? AND id='D1'", (KEPT,))
            db.commit()
        self.assertEqual(self.apply('remove-diner', '--meal', GONE, '--diner', 'D2')[0], 0)
        self.assertEqual(self.hidden(self.olive), (['ZQCarolName', 'keptcarolname'], 2))

    def test_delete_account_clears_only_its_own(self):
        self.assertEqual(self.apply('delete-account', '--account', self.olive.account_id, '--keep-meals')[0], 0)
        self.assertEqual(self.dump(self.olive.account_id)['account_hidden_diners'], [])
        self.assertEqual(self.hidden(self.bob), (['keptcarolname', 'zqcarolname'], 2))

    def test_a_database_from_before_the_table(self):
        with self.db() as db:
            db.execute('DROP TABLE account_hidden_diners')
            db.commit()
        self.assertEqual(self.apply('remove-diner', '--meal', GONE, '--diner', 'D2')[0], 0)
        self.assertEqual(self.apply('delete-meal', '--meal', GONE)[0], 0)
        self.assertEqual(self.apply('delete-account', '--account', self.olive.account_id, '--keep-meals')[0], 0)


class DeletePhotoTests(ErasureCase):
    def test_photo_of_a_finalized_meal_goes_and_the_meal_stays(self):
        app = self.open()
        self.assertCode('finalized', app.delete_receipt_photo, self.creds[GONE]['O'], GONE)
        before = self.dump()
        self.assertEqual(self.apply('delete-photo', '--meal', GONE)[0], 0)
        after = self.dump()
        for table in before:
            if table not in ('receipt_photos', 'account_audit_events'):
                self.assertEqual(after[table], before[table], table)
        self.assertEqual(len(after['receipt_photos']), 1)
        self.assertEqual([p[:len(KEPT)] for p in self.photo_names()], [KEPT])
        self.assertEqual(self.events(), [('admin_deleted_photo', None, GONE, None, 'cli')])
        self.assertIsNotNone(app.snapshot(self.creds[GONE]['O'], GONE).calculation)
        self.assertCode('photo_not_found', app.get_receipt_photo, self.creds[GONE]['O'], GONE)
        self.assertIn('no_photo', self.run_cli('delete-photo', '--meal', GONE)[2])


    def test_missing_photo_is_refused_unless_acknowledged(self):
        next(self.photos.glob(f'{GONE}_*')).unlink()
        status, _, err = self.run_cli('delete-photo', '--meal', GONE)
        self.assertEqual(status, 1)
        self.assertIn('Check --photos', err)
        self.assertEqual(self.apply('delete-photo', '--meal', GONE, '--photo-missing-ok')[0], 0)


class DeleteAccountTests(ErasureCase):
    def test_refuses_while_meals_are_linked(self):
        before = self.dump()
        code = self.code_for('delete-account', '--account', self.olive.account_id)
        status, out, err = self.run_cli('delete-account', '--account', self.olive.account_id, '--confirm', code)
        self.assertEqual(status, 1)
        self.assertIn('--keep-meals', err)
        self.assertIn(f'{GONE} as O (organizer)', out)
        self.assertEqual(self.dump(), before)

    def test_keep_meals_erases_the_account_only(self):
        authority = self.open()
        with self.assertRaises(AuthorityError):
            authority.sign_in_with_password('olive@example.com', 'wrong password here')
        authority.close()
        with self.db() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM account_login_throttle').fetchone()[0], 1)
        others, meals = self.dump(self.bob.account_id), self.dump()['participants']
        self.assertEqual(self.apply('delete-account', '--account', self.olive.account_id, '--keep-meals')[0], 0)
        for table, rows in self.dump().items():
            for row in rows:
                for trace in (self.olive.account_id, 'olive@example.com', 'Zqolive'):
                    self.assertNotIn(trace, row, table)
        raw = self.raw_bytes()
        self.assertNotIn(b'olive@example.com', raw)
        self.assertNotIn(b'zqolive', raw)
        self.assertEqual(self.dump()['account_login_throttle'], [])
        self.assertEqual(self.dump(self.bob.account_id), others)
        self.assertEqual(self.dump()['participants'], meals)
        self.assertEqual(self.events(), [('admin_deleted_account', None, None, None, 'cli')])
        app = self.open()
        self.assertCode('invalid_session', app.authenticate_account, AccountCredential(self.olive.token))
        self.assertEqual(app.authenticate_account(AccountCredential(self.bob.token)).account_id, self.bob.account_id)
        self.assertNotEqual(self.register_on(app), self.olive.account_id)

    def register_on(self, app):
        return app.register_password_account('olive@example.com', 'correct horse battery', 'Olive again').account_id

    def test_unlinked_seat_is_still_listed_and_refused(self):
        with self.db() as db:
            db.execute('UPDATE account_meal_memberships SET revoked=1 WHERE account_id=?', (self.bob.account_id,))
            db.commit()
        code = self.code_for('delete-account', '--account', self.bob.account_id)
        status, out, err = self.run_cli('delete-account', '--account', self.bob.account_id, '--confirm', code)
        self.assertEqual(status, 1)
        self.assertIn(f'{GONE} as D1 (seat no longer linked)', out)
        self.assertIn('--keep-meals', err)

    def test_find_account_shows_whether_the_email_was_verified(self):
        self.assertIn('email_verified=no', self.run_cli('find-account', '--email', 'bob@example.com')[1])

    def test_account_without_meals_needs_no_flag(self):
        for meal in (GONE, KEPT):
            self.apply('delete-meal', '--meal', meal)
        self.assertEqual(self.apply('delete-account', '--account', self.olive.account_id)[0], 0)

    def test_unknown_account_and_database_without_accounts(self):
        self.assertIn('account_not_found', self.run_cli('delete-account', '--account', 'acct_nope')[2])
        with self.db() as db:
            db.execute('PRAGMA foreign_keys=OFF')
            db.execute('DROP TABLE accounts')
            db.commit()
        self.assertIn('accounts_not_initialized', self.run_cli('delete-account', '--account', 'acct_nope')[2])


class RemoveDinerTests(ErasureCase):
    def finalized_amount(self, participant):
        authority = self.open()
        return authority._finalized_allocation(self.creds[GONE]['O'], GONE, participant)['amountCents']

    def test_name_and_typed_text_go_but_the_bill_stays(self):
        others, triggers = self.dump(KEPT), self.triggers()
        app = self.open()
        before = app.snapshot(self.creds[GONE]['O'], GONE)
        _, out, _ = self.run_cli('remove-diner', '--meal', GONE, '--diner', 'D1')
        self.assertIn("D1 ('zqbobname') becomes 'Removed diner (D1)'", out)
        # The reported note, and the copy made when the organizer confirmed it.
        self.assertIn('Notes and reasons they typed, cleared: 2', out)
        self.assertIn('Stored requests with that text, cleared: 1', out)
        self.assertIn('still linked to this seat', out)
        self.assertNotIn('can still open this meal', out)  # the fixture's session is long expired
        with self.db() as db:
            db.execute("UPDATE sessions SET expires=9e11 WHERE meal_id=? AND participant_id='D1'", (GONE,))
            db.commit()
        self.assertIn('can still open this meal', self.run_cli('remove-diner', '--meal', GONE, '--diner', 'D1')[1])
        with self.db() as db:
            db.execute("UPDATE sessions SET expires=13600 WHERE meal_id=? AND participant_id='D1'", (GONE,))
            db.commit()
        self.assertNotIn('zqbobnote', out)
        self.assertIn('payment details and QR code, deleted: none stored', out)
        self.assertIn('Transfer screenshots they sent or were sent, deleted: none stored', out)
        self.assertEqual(self.apply('remove-diner', '--meal', GONE, '--diner', 'D1')[0], 0)
        self.assertEqual(len(self.dump(GONE)['payment_details']), 1)  # the organizer's

        raw = self.raw_bytes()
        self.assertNotIn(b'zqbobname', raw)
        self.assertNotIn(b'zqbobnote', raw)
        self.assertIn(b'zqorgnote', raw)   # typed by someone else
        self.assertIn(b'zqcarolname', raw)
        self.assertEqual((self.dump(KEPT), self.triggers()), (others, triggers))
        after = app.snapshot(self.creds[GONE]['O'], GONE)
        self.assertEqual(after.revision, before.revision)
        for part in ('calculation', 'funding'):
            self.assertEqual(repr(getattr(after, part)),
                             repr(getattr(before, part)).replace('zqbobname', 'Removed diner (D1)'))
        self.assertEqual([(t.sender_id, t.receiver_id, t.amount_sen) for t in after.settlement.transfers],
                         [(t.sender_id, t.receiver_id, t.amount_sen) for t in before.settlement.transfers])
        self.assertEqual(self.finalized_amount('D1'), 3000)
        with self.db() as db:
            for body, digest in db.execute('SELECT body, digest FROM commands'):
                self.assertEqual(digest, hashlib.sha256(b'settletable-command-digest-v1\0' + body).digest())
        self.assertEqual(self.events(), [('admin_removed_diner', None, GONE, 'D1', 'cli')])

    def test_organizer_texts_of_every_kind_are_cleared(self):
        _, out, _ = self.run_cli('remove-diner', '--meal', GONE, '--diner', 'O')
        # Reversed contribution, two declined reports, recorded transfer and its reversal.
        self.assertIn('Notes and reasons they typed, cleared: 5', out)
        self.assertIn('Stored requests with that text, cleared: 5', out)
        self.assertIn('payment details and QR code, deleted: yes', out)
        self.assertIn('Transfer screenshots they sent or were sent, deleted: 1', out)
        self.assertNotIn('zqorgaccount', out)
        self.assertEqual(self.apply('remove-diner', '--meal', GONE, '--diner', 'O')[0], 0)
        raw = self.raw_bytes()
        for text in (b'zqorgname', b'zqorgreason', b'zqorgdecline', b'zqorgnote', b'zqorgreverse',
                     b'zqorgrefusal', b'zqorgbank', b'zqorgaccount'):
            self.assertNotIn(text, raw)
        self.assertEqual(self.dump(GONE)['payment_details'], [])
        self.assertEqual(self.dump(GONE)['transfer_screenshots'], [])
        self.assertEqual(len(self.dump(KEPT)['transfer_screenshots']), 1)
        self.assertNotIn(b'zqcarolshot', self.raw_bytes())
        self.assertEqual(len(self.dump(KEPT)['payment_details']), 1)
        self.assertIn(b'zqbobnote', raw)
        self.assertIn(b'zqcarolnote', raw)
        self.assertEqual(self.finalized_amount('D2'), 7000)

    def test_join_request_name_goes_too(self):
        _, out, _ = self.run_cli('remove-diner', '--meal', GONE, '--diner', 'D2')
        self.assertIn('Join requests renamed: 1', out)
        self.assertIn('Transfer screenshots they sent or were sent, deleted: 1', out)  # the one they sent
        self.assertEqual(self.apply('remove-diner', '--meal', GONE, '--diner', 'D2')[0], 0)
        self.assertNotIn(b'zqcarolname', self.raw_bytes())
        self.assertNotIn(b'zqcarolshot', self.raw_bytes())
        self.assertEqual(len(self.dump(KEPT)['transfer_screenshots']), 1)
        self.assertEqual(len(self.dump(GONE)['join_requests']), 1)

    def test_a_database_from_before_screenshots_and_payment_details(self):
        with self.db() as db:
            db.execute('DROP TRIGGER delete_resolved_transfer_screenshot')
            db.execute('DROP TABLE transfer_screenshots')
            db.execute('DROP TABLE payment_details')
            db.commit()
        _, out, _ = self.run_cli('remove-diner', '--meal', GONE, '--diner', 'D2')
        self.assertIn('Transfer screenshots they sent or were sent, deleted: none stored', out)
        self.assertEqual(self.apply('remove-diner', '--meal', GONE, '--diner', 'D2')[0], 0)

    def test_unknown_meal_or_diner(self):
        self.assertIn('diner_not_found', self.run_cli('remove-diner', '--meal', GONE, '--diner', 'D9')[2])
        self.assertIn('meal_not_found', self.run_cli('remove-diner', '--meal', 'nope', '--diner', 'D1')[2])
        self.assertIn('invalid_input', self.run_cli('remove-diner', '--meal', 'a b', '--diner', 'D1')[2])


class BoundaryTests(unittest.TestCase):
    def test_web_application_never_imports_erasure(self):
        package = Path(erasure.__file__).parent
        importers = [p.name for p in package.rglob('*.py')
                     if re.search(r'^\s*(?:from|import)\b.*\berasure\b', p.read_text(encoding='utf-8'), re.M)]
        self.assertEqual(importers, ['admin.py'])


if __name__ == '__main__':
    unittest.main()
