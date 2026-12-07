"""Offline organizer recovery CLI (.scratch/account-phase4/SPEC.md §4)."""
from contextlib import closing
import io
from pathlib import Path
import sqlite3
import subprocess
import sys
import unittest
from unittest import mock

from settletable import admin
from settletable.authority import AccountCredential, Authority, Participant
from test_account_identity import AccountTestCase

REPO = Path(__file__).resolve().parent.parent


class AdminCase(AccountTestCase):
    PEOPLE = (Participant('O', 'Olive', True), Participant('B', 'Bob'))

    def setUp(self):
        super().setUp()
        self.boot = self.authority.bootstrap('meal-1', self.PEOPLE)
        self.alice = self.register()
        self.authority.close()  # the CLI works on the file, as on the host

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        code = admin.main([str(a) for a in argv], out=out, err=err)
        return code, out.getvalue(), err.getvalue()

    def link(self, *extra, meal='meal-1', account=None):
        return self.run_cli('link-organizer', '--db', self.path, '--meal', meal,
                            '--account', account or self.alice.account_id, *extra)

    def memberships(self):
        with self.db() as db:
            return db.execute('''SELECT account_id, meal_id, participant_id, association_method, revoked
                FROM account_meal_memberships ORDER BY account_id''').fetchall()

    def audit_events(self):
        with self.db() as db:
            return db.execute('''SELECT event, account_id, meal_id, participant_id, detail
                FROM account_audit_events WHERE event='admin_linked_organizer' ''').fetchall()

    def sql(self, statement, args=()):
        with self.db() as db:
            db.execute(statement, args)
            db.commit()


class LinkOrganizerTests(AdminCase):
    def test_dry_run_changes_nothing(self):
        before = self.path.read_bytes()
        code, out, err = self.link()
        self.assertEqual((code, err), (0, ''))
        self.assertIn('would link (dry run; nothing changed)', out)
        self.assertIn("Organizer: O ('Olive')", out)
        self.assertEqual(self.memberships(), [])
        self.assertEqual(self.audit_events(), [])
        self.assertEqual(self.path.read_bytes(), before)

    def test_confirm_links_and_audits(self):
        code, out, _ = self.link('--confirm')
        self.assertEqual(code, 0)
        self.assertIn('linked. The account now opens this meal as its organizer.', out)
        self.assertEqual(self.memberships(), [(self.alice.account_id, 'meal-1', 'O', 'admin_link', 0)])
        self.assertEqual(self.audit_events(), [('admin_linked_organizer', self.alice.account_id, 'meal-1', 'O', 'cli')])
        authority = self.open()
        self.assertEqual(authority.authenticate(AccountCredential(self.alice.token), 'meal-1'), ('O', True))
        listed = authority.list_account_meals(AccountCredential(self.alice.token)).meals
        self.assertEqual([(m.meal_id, m.is_organizer) for m in listed], [('meal-1', True)])
        # The legacy guest credential still works; nothing else changed.
        self.assertEqual(authority.authenticate(self.boot.sessions[0].credential, 'meal-1'), ('O', True))

    def test_second_confirm_is_a_no_op(self):
        self.link('--confirm')
        code, out, _ = self.link('--confirm')
        self.assertEqual(code, 0)
        self.assertIn('already linked; nothing to do.', out)
        self.assertEqual(len(self.audit_events()), 1)

    def test_refusals_change_nothing(self):
        bob = self.open().register_password_account('bob@example.com', 'correct horse battery', 'Bob')
        cases = [
            (dict(meal='meal-404'), 'meal_not_found'),
            (dict(account='acct_missing'), 'account_not_found'),
            (dict(meal='bad id!'), 'invalid_input'),
        ]
        for kwargs, code_name in cases:
            with self.subTest(code_name):
                code, out, err = self.link('--confirm', **kwargs)
                self.assertEqual((code, out), (1, ''))
                self.assertIn(f'Refused ({code_name})', err)
        self.sql("UPDATE accounts SET status='suspended' WHERE id=?", (bob.account_id,))
        code, _, err = self.link('--confirm', account=bob.account_id)
        self.assertEqual(code, 1)
        self.assertIn('account_inactive', err)
        self.assertEqual(self.memberships(), [])
        self.assertEqual(self.audit_events(), [])

    def test_never_takes_a_seat_from_another_live_account(self):
        authority = self.open()
        bob = authority.register_password_account('bob@example.com', 'correct horse battery', 'Bob')
        authority.bind_meal_membership(AccountCredential(bob.token), self.boot.sessions[0].credential, 'meal-1')
        for args in ((), ('--confirm',)):
            code, _, err = self.link(*args)
            self.assertEqual(code, 1)
            self.assertIn('seat_held_by_other_account', err)
        self.assertEqual(self.memberships(), [(bob.account_id, 'meal-1', 'O', 'verified_link', 0)])

    def test_replaces_a_revoked_binding(self):
        authority = self.open()
        bob = authority.register_password_account('bob@example.com', 'correct horse battery', 'Bob')
        authority.bind_meal_membership(AccountCredential(bob.token), self.boot.sessions[0].credential, 'meal-1')
        self.sql('UPDATE account_meal_memberships SET revoked=1')
        self.assertEqual(self.link('--confirm')[0], 0)
        self.assertEqual(self.memberships(), [(self.alice.account_id, 'meal-1', 'O', 'admin_link', 0)])

    def test_account_with_another_live_seat_is_refused(self):
        authority = self.open()
        authority.bind_meal_membership(AccountCredential(self.alice.token), self.boot.sessions[1].credential, 'meal-1')
        code, _, err = self.link('--confirm')
        self.assertEqual(code, 1)
        self.assertIn('account_holds_other_seat', err)
        self.sql('UPDATE account_meal_memberships SET revoked=1')
        self.assertEqual(self.link('--confirm')[0], 0)
        self.assertEqual(self.memberships(), [(self.alice.account_id, 'meal-1', 'O', 'admin_link', 0)])

    def test_meal_without_one_active_organizer_is_refused(self):
        self.sql("UPDATE participants SET active=0 WHERE meal_id='meal-1' AND id='O'")
        code, _, err = self.link('--confirm')
        self.assertEqual(code, 1)
        self.assertIn('no_active_organizer', err)

    def test_missing_database_is_never_created(self):
        missing = Path(self.temp.name) / 'nope.sqlite'
        for argv in (('link-organizer', '--db', missing, '--meal', 'meal-1', '--account', 'acct_x', '--confirm'),
                     ('find-account', '--db', missing, '--email', 'a@example.com'),
                     ('audit', '--db', missing)):
            code, _, err = self.run_cli(*argv)
            self.assertEqual(code, 1)
            self.assertIn('database file not found', err)
            self.assertFalse(missing.exists())

    def test_database_without_account_tables(self):
        legacy = Path(self.temp.name) / 'legacy.sqlite'
        with closing(sqlite3.connect(legacy)) as db:
            db.execute('CREATE TABLE meals (id TEXT PRIMARY KEY, state TEXT)')
            db.commit()
        code, _, err = self.run_cli('link-organizer', '--db', legacy, '--meal', 'meal-1', '--account', 'acct_x')
        self.assertEqual(code, 1)
        self.assertIn('accounts_not_initialized', err)
        code, _, err = self.run_cli('find-account', '--db', legacy, '--email', 'a@example.com')
        self.assertEqual(code, 1)
        code, out, _ = self.run_cli('audit', '--db', legacy)
        self.assertEqual((code, out), (0, 'No audit events (the audit table does not exist yet).\n'))

    def test_confirm_refusal_never_touches_the_file(self):
        # Review finding 2: the wrong file, even with --confirm, must not be migrated.
        legacy = Path(self.temp.name) / 'other-app.sqlite'
        with closing(sqlite3.connect(legacy)) as db:
            db.execute('CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT)')
            db.commit()
        before = legacy.read_bytes()
        code, _, err = self.run_cli('link-organizer', '--db', legacy, '--meal', 'meal-1', '--account', 'acct_x',
                                    '--confirm')
        self.assertEqual(code, 1)
        self.assertIn('accounts_not_initialized', err)
        self.assertEqual(legacy.read_bytes(), before)
        with closing(sqlite3.connect(legacy)) as db:
            self.assertEqual(db.execute('PRAGMA journal_mode').fetchone()[0], 'delete')
        before = self.path.read_bytes()
        self.assertEqual(self.link('--confirm', meal='meal-404')[0], 1)
        self.assertEqual(self.path.read_bytes(), before)

    def test_unreadable_path_is_a_clean_error(self):
        code, out, err = self.run_cli('audit', '--db', Path(self.temp.name))
        self.assertEqual((code, out), (1, ''))
        self.assertTrue(err.startswith('Error: '), err)

    def test_os_error_is_a_clean_error(self):
        with mock.patch.object(admin.tempfile, 'TemporaryDirectory', side_effect=PermissionError(13, 'Permission denied')):
            code, out, err = self.link('--confirm')
        self.assertEqual((code, out, err), (1, '', 'Error: Permission denied\n'))
        self.assertEqual(self.memberships(), [])

    def test_dry_run_does_not_migrate_an_older_database(self):
        self.sql('DROP TABLE account_audit_events')
        self.assertEqual(self.link()[0], 0)
        with self.db() as db:
            self.assertIsNone(db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='account_audit_events'").fetchone())

    def test_busy_database_exits_cleanly(self):
        with closing(sqlite3.connect(self.path, isolation_level=None)) as blocker:
            blocker.execute('BEGIN IMMEDIATE')
            code, _, err = self.link('--confirm')
            blocker.execute('ROLLBACK')
        self.assertEqual(code, 1)
        self.assertIn('busy', err)
        self.assertEqual(self.memberships(), [])

    # Failure injection (SPEC §6): the link and its audit row commit together.
    def test_failure_before_commit_leaves_nothing(self):
        def hook(stage):
            if stage == 'before_commit':
                raise OSError('injected')

        authority = Authority(self.path, clock=lambda: self.now, failure_hook=hook)
        self.addCleanup(authority.close)
        self.assertCode('storage_error', authority.admin_link_organizer, 'meal-1', self.alice.account_id)
        self.assertEqual(self.memberships(), [])
        self.assertEqual(self.audit_events(), [])

    def test_failure_after_commit_is_uncertain_but_complete(self):
        def hook(stage):
            if stage == 'after_commit':
                raise OSError('injected')

        authority = Authority(self.path, clock=lambda: self.now, failure_hook=hook)
        self.addCleanup(authority.close)
        self.assertCode('commit_uncertain', authority.admin_link_organizer, 'meal-1', self.alice.account_id)
        self.assertEqual(len(self.memberships()), 1)
        self.assertEqual(len(self.audit_events()), 1)
        # Re-running reports the outcome.
        self.assertIn('already linked', self.link()[1])

    def test_output_holds_no_secrets(self):
        _, out, _ = self.link('--confirm')
        _, audit_out, _ = self.run_cli('audit', '--db', self.path)
        with self.db() as db:
            verifiers = [r[0].hex() for r in db.execute('SELECT verifier FROM account_sessions')]
        for secret in (self.alice.token, self.boot.sessions[0].credential, 'correct horse battery', *verifiers):
            self.assertNotIn(secret, out + audit_out)


class FindAndAuditTests(AdminCase):
    def test_find_account_by_email(self):
        code, out, _ = self.run_cli('find-account', '--db', self.path, '--email', '  ALICE@example.com ')
        self.assertEqual(code, 0)
        self.assertIn(self.alice.account_id, out)
        self.assertIn("name='Alice'", out)
        self.assertIn('signs_in_with=password', out)
        code, out, _ = self.run_cli('find-account', '--db', self.path, '--email', 'nobody@example.com')
        self.assertEqual((code, out), (1, 'No account matches that email.\n'))

    def test_find_account_by_google_email(self):
        authority = self.open()
        grant = authority.sign_in_with_verified_identity('google', 'sub-1', email='gwen@gmail.com',
                                                         email_verified=False, display_name='Gwen')
        code, out, _ = self.run_cli('find-account', '--db', self.path, '--email', 'gwen@gmail.com')
        self.assertEqual(code, 0)
        self.assertIn(grant.account_id, out)
        self.assertIn('signs_in_with=google', out)

    def test_audit_listing(self):
        self.link('--confirm')
        code, out, _ = self.run_cli('audit', '--db', self.path, '--limit', '1')
        self.assertEqual(code, 0)
        lines = out.splitlines()
        self.assertEqual(len(lines), 1)
        self.assertIn('admin_linked_organizer', lines[0])
        self.assertIn('detail=cli', lines[0])
        code, out, _ = self.run_cli('audit', '--db', self.path, '--account', self.alice.account_id)
        self.assertEqual([line.split()[2] for line in out.splitlines()], ['admin_linked_organizer', 'account_created'])
        for bad in ('0', '1001'):
            self.assertEqual(self.run_cli('audit', '--db', self.path, '--limit', bad)[0], 1)


class ModuleBoundaryTests(unittest.TestCase):
    def test_runs_as_a_module(self):
        result = subprocess.run([sys.executable, '-m', 'settletable.admin', '--help'], cwd=REPO,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        for command in ('find-account', 'link-organizer', 'audit'):
            self.assertIn(command, result.stdout)

    def test_web_app_never_imports_the_admin_module(self):
        script = 'import sys, settletable.wsgi, settletable.transport; print("settletable.admin" in sys.modules)'
        result = subprocess.run([sys.executable, '-c', script], cwd=REPO, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.stdout.strip(), 'False', result.stderr)


if __name__ == '__main__':
    unittest.main()
