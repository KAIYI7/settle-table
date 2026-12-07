"""Account security audit log (.scratch/account-phase4/SPEC.md §3)."""
from unittest import mock
from urllib.parse import parse_qs, urlparse

from settletable import accounts, authority as authority_module
from settletable.authority import (
    AccountCredential, AuthorityError, Participant, RevokeMembership, RevokeSession,
)
from account_route_support import AccountRouteCase
from test_account_identity import PASSWORD, AccountTestCase


def audit_rows(case, account_id=...):
    with case.db() as db:
        sql = 'SELECT event, account_id, meal_id, participant_id, detail FROM account_audit_events'
        if account_id is ...:
            return db.execute(sql + ' ORDER BY id').fetchall()
        return db.execute(sql + ' WHERE account_id IS ? ORDER BY id', (account_id,)).fetchall()


def events(case, account_id=...):
    return [(row[0], row[4]) for row in audit_rows(case, account_id)]


class AuditEventTests(AccountTestCase):
    PEOPLE = (Participant('O', 'Olive', True), Participant('B', 'Bob'), Participant('C', 'Cara'))

    def google(self, subject='sub-1'):
        return self.authority.sign_in_with_verified_identity(
            'google', subject, email='gwen@gmail.com', email_verified=True, display_name='Gwen')

    def test_password_lifecycle_events(self):
        grant = self.register()
        token = AccountCredential(grant.token)
        self.assertCode('invalid_credentials', self.authority.sign_in_with_password, 'alice@example.com', 'wrong password!!')
        self.assertCode('invalid_credentials', self.authority.sign_in_with_password, 'nobody@example.com', PASSWORD)
        self.authority.sign_in_with_password('alice@example.com', PASSWORD)
        self.assertCode('invalid_credentials', self.authority.change_password, token, 'wrong password!!', 'new horse battery 2')
        self.authority.change_password(token, PASSWORD, 'new horse battery 2')
        self.authority.revoke_account_session(token)
        other = AccountCredential(self.authority.sign_in_with_password('alice@example.com', 'new horse battery 2').token)
        self.authority.revoke_account_session(other, audit=False)
        third = AccountCredential(self.authority.sign_in_with_password('alice@example.com', 'new horse battery 2').token)
        self.authority.revoke_all_account_sessions(third)
        self.assertEqual(events(self, grant.account_id), [
            ('account_created', 'password'),
            ('signin_failed', 'password'),
            ('signin_succeeded', 'password'),
            ('password_changed', None),
            ('signed_out', None),
            ('signin_succeeded', 'password'),
            ('signin_succeeded', 'password'),
            ('signed_out_everywhere', None),
        ])
        # The wrong-password change attempt is counted by the throttle but is not a sign-in event.
        self.assertEqual(events(self, None), [('signin_failed', 'password')])

    def test_google_events(self):
        first = self.google()
        self.google()
        self.assertEqual(events(self, first.account_id),
                         [('account_created', 'google'), ('signin_succeeded', 'google')])

    def test_rows_hold_no_secrets(self):
        grant = self.register()
        self.authority.sign_in_with_password('alice@example.com', PASSWORD)
        self.assertCode('invalid_credentials', self.authority.sign_in_with_password, 'alice@example.com', 'guess guess guess')
        self.authority.bootstrap('meal-1', self.PEOPLE, account=AccountCredential(grant.token))
        with self.db() as db:
            dump = repr(db.execute('SELECT * FROM account_audit_events').fetchall())
            verifiers = [row[0].hex() for row in db.execute('SELECT verifier FROM account_sessions')]
        for secret in ('alice@example.com', PASSWORD, 'guess guess guess', grant.token, *verifiers):
            self.assertNotIn(secret, dump)

    def test_seat_link_and_unlink_events(self):
        account = AccountCredential(self.register().token)
        account_id = self.authority.authenticate_account(account).account_id
        self.authority.bootstrap('meal-1', self.PEOPLE, account=account)
        boot = self.authority.bootstrap('meal-2', self.PEOPLE)
        org = boot.sessions[0].credential
        self.authority.bind_meal_membership(account, boot.sessions[1].credential, 'meal-2')
        # An idempotent re-bind changes nothing and records nothing.
        self.authority.bind_meal_membership(account, boot.sessions[1].credential, 'meal-2')
        revision = self.authority.snapshot(org, 'meal-2').revision
        self.authority.apply(org, 'meal-2', RevokeSession('rs-1', revision, 'B'))
        invite = self.authority.issue_invitation(org, 'meal-2', 'B')
        fresh = self.authority.redeem_invitation(invite.token, 'meal-2')
        self.authority.bind_meal_membership(account, fresh.credential, 'meal-2')
        invite = self.authority.issue_invitation(org, 'meal-2', 'B')
        self.authority.redeem_invitation(invite.token, 'meal-2')
        revision = self.authority.snapshot(org, 'meal-2').revision
        self.authority.apply(org, 'meal-2', RevokeMembership('rm-1', revision, 'C'))
        self.assertEqual([r for r in audit_rows(self, account_id) if r[0].startswith('seat_')], [
            ('seat_linked', account_id, 'meal-1', 'O', 'creator'),
            ('seat_linked', account_id, 'meal-2', 'B', 'verified_link'),
            ('seat_unlinked', account_id, 'meal-2', 'B', 'seat_revoked'),
            ('seat_linked', account_id, 'meal-2', 'B', 'verified_link'),
            ('seat_unlinked', account_id, 'meal-2', 'B', 'seat_rekeyed'),
        ])

    def test_vocabulary_is_closed(self):
        self.assertCode('invalid_input', self.authority.record_signin_failure, 'password')
        self.assertCode('invalid_input', self.authority.record_signin_failure, 'anything')
        self.authority.record_signin_failure('google_token_invalid')
        self.assertEqual(events(self), [('signin_failed', 'google_token_invalid')])

        def bad():
            self.authority._audit('signin_failed', detail='<script>')

        self.assertCode('storage_error', self.authority._run_write, bad)
        self.assertEqual(len(events(self)), 1)

    # A1: the audit row and the event commit or roll back together.
    def test_failed_commit_leaves_no_row(self):
        self.authority.close()

        def hook(stage):
            if stage == 'before_commit':
                raise OSError('injected')

        failing = authority_module.Authority(self.path, clock=lambda: self.now, password_hasher=self.hasher,
                                             failure_hook=hook)
        self.addCleanup(failing.close)
        self.assertCode('storage_error', failing.register_password_account, 'alice@example.com', PASSWORD, 'Alice')
        with self.db() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM accounts').fetchone()[0], 0)
        self.assertEqual(events(self), [])

    def failing(self, stage):
        def hook(seen):
            if seen == stage:
                raise OSError('injected')

        authority = authority_module.Authority(self.path, clock=lambda: self.now, password_hasher=self.hasher,
                                               failure_hook=hook)
        self.addCleanup(authority.close)
        return authority

    def seat_state(self):
        with self.db() as db:
            return (db.execute('SELECT account_id, meal_id, participant_id, revoked FROM account_meal_memberships '
                               'ORDER BY meal_id').fetchall(),
                    db.execute("SELECT meal_id, participant_id, detail FROM account_audit_events "
                               "WHERE event='seat_linked' ORDER BY id").fetchall())

    # SPEC §6: failure injection during account linking (review finding 6).
    def test_bootstrap_link_failure_injection(self):
        account = AccountCredential(self.register().token)
        account_id = self.authority.authenticate_account(account).account_id
        self.assertCode('storage_error', self.failing('before_commit').bootstrap, 'meal-1', self.PEOPLE,
                        account=account)
        self.assertFalse(self.authority.meal_exists('meal-1'))
        self.assertEqual(self.seat_state(), ([], []))
        self.assertCode('commit_uncertain', self.failing('after_commit').bootstrap, 'meal-1', self.PEOPLE,
                        account=account)
        self.assertEqual(self.seat_state(), ([(account_id, 'meal-1', 'O', 0)], [('meal-1', 'O', 'creator')]))

    def test_bind_failure_injection(self):
        boot = self.authority.bootstrap('meal-1', self.PEOPLE)
        account = AccountCredential(self.register().token)
        account_id = self.authority.authenticate_account(account).account_id
        guest = boot.sessions[1].credential
        self.assertCode('storage_error', self.failing('before_commit').bind_meal_membership, account, guest, 'meal-1')
        self.assertEqual(self.seat_state(), ([], []))
        self.assertCode('invalid_session', self.authority.snapshot, account, 'meal-1')
        self.assertCode('commit_uncertain', self.failing('after_commit').bind_meal_membership, account, guest, 'meal-1')
        self.assertEqual(self.seat_state(), ([(account_id, 'meal-1', 'B', 0)], [('meal-1', 'B', 'verified_link')]))
        self.assertEqual(self.authority.authenticate(account, 'meal-1'), ('B', False))

    def test_audit_insert_failure_rolls_back_the_event(self):
        grant = self.register()
        account = AccountCredential(grant.token)
        with self.db() as db:
            db.execute('DROP TABLE account_audit_events')
            db.commit()
        self.assertCode('storage_error', self.authority.bootstrap, 'meal-1', self.PEOPLE, account=account)
        self.assertFalse(self.authority.meal_exists('meal-1'))
        self.assertCode('storage_error', self.authority.revoke_all_account_sessions, account)
        self.authority.authenticate_account(account)  # still signed in

    # A3: bounded growth.
    def test_pruning_keeps_pools_apart(self):
        grant = self.register()
        with mock.patch.multiple(authority_module, AUDIT_KEEP_FAILURES_PER_ACCOUNT=3,
                                 AUDIT_KEEP_OTHER_PER_ACCOUNT=4, AUDIT_KEEP_ANONYMOUS=2):
            for _ in range(6):
                self.authority.sign_in_with_password('alice@example.com', PASSWORD)
            for _ in range(8):
                self.assertCode('invalid_credentials', self.authority.sign_in_with_password,
                                'alice@example.com', 'wrong password!!')
                self.assertCode('invalid_credentials', self.authority.sign_in_with_password,
                                'ghost@example.com', 'wrong password!!')
                self.now += 100  # stay under the lockout
        rows = events(self, grant.account_id)
        self.assertEqual(rows.count(('signin_failed', 'password')), 3)
        # A burst of failures never evicts the account's other history.
        self.assertEqual(rows.count(('signin_succeeded', 'password')), 4)
        self.assertEqual(len(events(self, None)), 2)

    def test_total_cap_counts_rows(self):
        with mock.patch.multiple(authority_module, AUDIT_KEEP_TOTAL=5, AUDIT_TOTAL_CHECK_EVERY=1):
            for _ in range(9):
                self.authority.record_signin_failure('google_cancelled')
        with self.db() as db:
            self.assertEqual(db.execute('SELECT COUNT(*), MIN(id), MAX(id) FROM account_audit_events').fetchone(),
                             (5, 5, 9))

    def test_anonymous_churn_never_evicts_account_history(self):
        # Review finding 1: pool pruning burns ids, so an id-based backstop let a flood of
        # anonymous failures delete every account's history while the table stayed small.
        grant = self.register()
        with mock.patch.multiple(authority_module, AUDIT_KEEP_TOTAL=50, AUDIT_KEEP_ANONYMOUS=5,
                                 AUDIT_TOTAL_CHECK_EVERY=1):
            for _ in range(200):
                self.authority.record_signin_failure('google_token_invalid')
        self.assertEqual(events(self, grant.account_id), [('account_created', 'password')])
        self.assertEqual(len(events(self, None)), 5)

    def test_total_cap_runs_only_every_nth_insert(self):
        with mock.patch.multiple(authority_module, AUDIT_KEEP_TOTAL=3, AUDIT_KEEP_ANONYMOUS=100,
                                 AUDIT_TOTAL_CHECK_EVERY=4):
            for _ in range(6):
                self.authority.record_signin_failure('google_cancelled')
        with self.db() as db:
            # Pruned to 3 at id 4, then ids 5 and 6 were added.
            self.assertEqual([r[0] for r in db.execute('SELECT id FROM account_audit_events ORDER BY id')],
                             [2, 3, 4, 5, 6])

    def test_expired_session_logout_is_not_a_sign_out(self):
        grant = self.register(session_ttl=300)
        self.now += 301
        self.authority.revoke_account_session(AccountCredential(grant.token))
        self.assertEqual(events(self, grant.account_id), [('account_created', 'password')])


class AuditRouteTests(AccountRouteCase):
    def rows(self):
        return [(r[0], r[1]) for r in self.app.get_authority()._db.execute(
            'SELECT event, detail FROM account_audit_events ORDER BY id').fetchall()]

    def test_logout_is_recorded_but_a_replaced_token_is_not(self):
        browser = self.browser()
        self.assertEqual(browser.register().status, 201)
        self.assertEqual(browser.login().status, 200)  # replaces the sign-up token silently
        self.assertEqual(browser.post('/api/auth/logout', {}).status, 200)
        self.assertEqual(self.rows(), [('account_created', 'password'), ('signin_succeeded', 'password'),
                                       ('signed_out', None)])

    def test_google_failures_are_recorded_without_detail_text(self):
        browser = self.browser()
        start = browser.google_start()
        state = parse_qs(urlparse(start.location).query)['state'][0]
        response = browser.get(f'{accounts.CALLBACK_PATH}?state={state}&error=access_denied')
        self.assertEqual(response.location, '/#/signin?error=google_cancelled')
        self.fake_google.raise_error = True
        self.assertEqual(self.google_sign_in(browser).location, '/#/signin?error=google_exchange_failed')
        self.fake_google.raise_error = False
        # A forged or replayed state is rejected before anything is recorded.
        self.assertEqual(browser.get(f'{accounts.CALLBACK_PATH}?state=forged&code=x').location,
                         '/#/signin?error=google_state_mismatch')
        self.assertEqual(self.rows(), [('signin_failed', 'google_cancelled'),
                                       ('signin_failed', 'google_exchange_failed')])

    def test_recording_failure_never_changes_the_redirect(self):
        browser = self.browser()
        with mock.patch.object(authority_module.Authority, 'record_signin_failure',
                               side_effect=AuthorityError('busy')):
            self.fake_google.raise_error = True
            self.assertEqual(self.google_sign_in(browser).location, '/#/signin?error=google_exchange_failed')

    def test_google_sign_in_success_is_recorded(self):
        browser = self.browser()
        self.assertEqual(self.google_sign_in(browser).location, '/')
        self.assertEqual(self.rows(), [('account_created', 'google')])

    def test_no_route_reads_the_audit_log(self):
        browser = self.browser()
        browser.register()
        for path in ('/api/auth/audit', '/api/auth/events', '/api/admin/audit', '/api/audit'):
            self.assertEqual(browser.get(path).status, 404, path)
