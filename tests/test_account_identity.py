"""Functional tests for the account identity foundation (.scratch/account-identity/SPEC.md)."""
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

from settletable import identity
from settletable.authority import (
    AccountCredential, AccountInfo, AccountSessionGrant, Authority, AuthorityError, Participant,
)

FAST = identity.ScryptHasher(n=2 ** 8, r=8, p=1)
PASSWORD = 'correct horse battery'


class AccountTestCase(unittest.TestCase):
    hasher = FAST

    def setUp(self):
        scratch = Path('.local/tests')
        scratch.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'accounts.sqlite'
        self.now = 10_000.0
        self.authority = self.open()

    def open(self, hasher=None):
        authority = Authority(self.path, clock=lambda: self.now, password_hasher=hasher or self.hasher)
        self.addCleanup(authority.close)
        return authority

    def register(self, email='alice@example.com', password=PASSWORD, name='Alice', **kw):
        return self.authority.register_password_account(email, password, name, **kw)

    def assertCode(self, code, function, *args, **kwargs):
        with self.assertRaises(AuthorityError) as caught:
            function(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)

    def db(self):
        return closing(sqlite3.connect(self.path))


class IdentityHelperTests(unittest.TestCase):
    def test_email_normalization(self):
        self.assertEqual(identity.normalize_email('  Alice.B+tag@Example.COM '), 'alice.b+tag@example.com')
        for bad in ('', 'alice', 'alice@', '@example.com', 'a@b', 'a..b@example.com', '.a@example.com',
                    'ālice@example.com', 'a b@example.com', 'a@-example.com', 'x' * 65 + '@example.com',
                    None, 42):
            with self.subTest(bad=bad), self.assertRaises(identity.IdentityError):
                identity.normalize_email(bad)

    def test_password_normalization_and_policy(self):
        self.assertEqual(identity.normalize_password('ｐａｓｓｗｏｒｄ'), 'password')
        for bad in ('', 'x' * 129, 'tab\there', None, b'bytes'):
            with self.subTest(bad=bad), self.assertRaises(identity.IdentityError):
                identity.normalize_password(bad)
        for weak in ('short pass', 'password1234', 'Password1234', 'aaaaaaaaaaaaaaa', 'abababababab',
                     'alice@example.com', 'alicewonder1'):
            with self.subTest(weak=weak), self.assertRaises(identity.IdentityError) as caught:
                identity.check_password_policy(weak, 'alicewonder@example.com' if weak.startswith('alicew')
                                               else 'alice@example.com')
            self.assertEqual(caught.exception.code, 'weak_password')
        identity.check_password_policy(PASSWORD, 'alice@example.com')

    def test_hasher_round_trip_and_rehash(self):
        stored = FAST.hash(PASSWORD)
        self.assertTrue(FAST.verify(PASSWORD, stored))
        self.assertFalse(FAST.verify(PASSWORD + '!', stored))
        self.assertNotIn(stored.hash.hex(), repr(stored))
        self.assertFalse(FAST.needs_rehash(stored))
        self.assertTrue(identity.ScryptHasher(n=2 ** 9).needs_rehash(stored))
        self.assertFalse(FAST.verify_dummy(PASSWORD))
        for bad in (identity.PasswordHash('scrypt-v1', 2 ** 20, 8, 1, stored.salt, stored.hash),
                    identity.PasswordHash('scrypt-v1', '256', 8, 1, stored.salt, stored.hash),
                    identity.PasswordHash('scrypt-v1', 2 ** 8, 8, 1, 'salt', stored.hash),
                    identity.PasswordHash('bcrypt', 2 ** 8, 8, 1, stored.salt, stored.hash),
                    identity.PasswordHash('scrypt-v1', 2 ** 8, 8, 1, stored.salt, stored.hash[:16])):
            self.assertFalse(FAST.verify(PASSWORD, bad))

    def test_default_parameters_meet_owasp_minimum(self):
        hasher = identity.ScryptHasher()
        self.assertEqual((hasher.n, hasher.r, hasher.p), (2 ** 17, 8, 1))
        stored = hasher.hash(PASSWORD)
        self.assertTrue(hasher.verify(PASSWORD, stored))

    def test_hasher_rejects_bad_parameters(self):
        for kwargs in ({'n': 1000}, {'n': 2 ** 21}, {'r': 0}, {'p': 17}, {'n': 2 ** 20, 'r': 8},
                       {'n': 2 ** 19, 'r': 32}, {'n': 2.0 ** 8}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                identity.ScryptHasher(**kwargs)


class SchemaTests(AccountTestCase):
    def test_additive_migration_keeps_existing_meals(self):
        boot = self.authority.bootstrap('meal-1', (Participant('O', 'Olive', True), Participant('D', 'Dan')))
        before = self.authority.snapshot(boot.sessions[0].credential, 'meal-1')
        self.authority.close()
        with self.db() as db:
            for table in ('account_meal_memberships', 'account_sessions', 'account_passwords',
                          'account_identities', 'account_login_throttle', 'accounts'):
                db.execute(f'DROP TABLE {table}')
            db.commit()
        reopened = self.open()
        after = reopened.snapshot(boot.sessions[0].credential, 'meal-1')
        self.assertEqual(before, after)
        with self.db() as db:
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertTrue({'accounts', 'account_identities', 'account_passwords', 'account_sessions',
                         'account_meal_memberships', 'account_login_throttle'} <= tables)
        Authority(self.path, clock=lambda: self.now, password_hasher=FAST).close()  # idempotent reopen


class PasswordAccountTests(AccountTestCase):
    def test_register_and_authenticate(self):
        grant = self.register(email=' Alice@Example.com ', name=' Alice ')
        self.assertIsInstance(grant, AccountSessionGrant)
        self.assertTrue(grant.created)
        self.assertTrue(grant.account_id.startswith('acct_'))
        self.assertEqual(len(grant.token), 43)
        self.assertEqual(grant.expires, self.now + 2592000)
        info = self.authority.authenticate_account(AccountCredential(grant.token))
        self.assertEqual(info, AccountInfo(grant.account_id, 'Alice', 'alice@example.com', False, ('password',)))

    def test_duplicate_email_is_rejected(self):
        self.register()
        self.assertCode('account_exists', self.register, email='ALICE@example.com ')

    def test_input_validation(self):
        self.assertCode('invalid_email', self.register, email='not-an-email')
        self.assertCode('weak_password', self.register, password='short')
        self.assertCode('weak_password', self.register, password='password1234')
        self.assertCode('invalid_input', self.register, name='')
        self.assertCode('invalid_input', self.register, session_ttl=10)
        self.assertCode('invalid_input', self.register, session_ttl=7776001)

    def test_sign_in(self):
        created = self.register()
        grant = self.authority.sign_in_with_password('ALICE@example.com', PASSWORD)
        self.assertEqual(grant.account_id, created.account_id)
        self.assertFalse(grant.created)
        self.assertNotEqual(grant.token, created.token)
        self.assertCode('invalid_credentials', self.authority.sign_in_with_password, 'alice@example.com', 'wrong password!')
        self.assertCode('invalid_credentials', self.authority.sign_in_with_password, 'bob@example.com', PASSWORD)
        self.assertCode('invalid_credentials', self.authority.sign_in_with_password, 'garbage', PASSWORD)
        self.assertCode('invalid_credentials', self.authority.sign_in_with_password, 'alice@example.com', None)

    def test_logout_this_device(self):
        grant = self.register()
        other = self.authority.sign_in_with_password('alice@example.com', PASSWORD)
        self.authority.revoke_account_session(AccountCredential(grant.token))
        self.assertCode('invalid_session', self.authority.authenticate_account, AccountCredential(grant.token))
        self.assertCode('invalid_session', self.authority.revoke_account_session, AccountCredential(grant.token))
        self.authority.authenticate_account(AccountCredential(other.token))

    def test_logout_everywhere(self):
        grant = self.register()
        other = self.authority.sign_in_with_password('alice@example.com', PASSWORD)
        self.assertEqual(self.authority.revoke_all_account_sessions(AccountCredential(grant.token)), 2)
        for token in (grant.token, other.token):
            self.assertCode('invalid_session', self.authority.authenticate_account, AccountCredential(token))

    def test_session_expiry(self):
        grant = self.register(session_ttl=300)
        self.now += 299
        self.authority.authenticate_account(AccountCredential(grant.token))
        self.now += 1
        self.assertCode('invalid_session', self.authority.authenticate_account, AccountCredential(grant.token))

    def test_session_cap_revokes_oldest(self):
        first = self.register()
        tokens = [first.token]
        for _ in range(20):
            self.now += 1
            tokens.append(self.authority.sign_in_with_password('alice@example.com', PASSWORD).token)
        self.assertCode('invalid_session', self.authority.authenticate_account, AccountCredential(tokens[0]))
        for token in tokens[1:]:
            self.authority.authenticate_account(AccountCredential(token))
        with self.db() as db:
            live = db.execute('SELECT COUNT(*) FROM account_sessions WHERE revoked=0').fetchone()[0]
        self.assertEqual(live, 20)

    def test_activity_timestamp_is_throttled(self):
        grant = self.register()
        credential = AccountCredential(grant.token)
        self.now += 100
        self.authority.authenticate_account(credential)
        with self.db() as db:
            self.assertEqual(db.execute('SELECT last_active_at FROM account_sessions').fetchone()[0], 10_000.0)
        self.now += 300
        self.authority.authenticate_account(credential)
        with self.db() as db:
            self.assertEqual(db.execute('SELECT last_active_at FROM account_sessions').fetchone()[0], 10_400.0)

    def test_change_password(self):
        grant = self.register()
        other = self.authority.sign_in_with_password('alice@example.com', PASSWORD)
        credential = AccountCredential(grant.token)
        self.assertCode('invalid_credentials', self.authority.change_password, credential, 'not my password', 'a brand new phrase')
        self.assertCode('weak_password', self.authority.change_password, credential, PASSWORD, 'short')
        self.authority.change_password(credential, PASSWORD, 'a brand new phrase')
        self.authority.authenticate_account(credential)
        self.assertCode('invalid_session', self.authority.authenticate_account, AccountCredential(other.token))
        self.assertCode('invalid_credentials', self.authority.sign_in_with_password, 'alice@example.com', PASSWORD)
        self.authority.sign_in_with_password('alice@example.com', 'a brand new phrase')

    def test_change_password_requires_password_login(self):
        grant = self.authority.sign_in_with_verified_identity(
            'google', 'sub-1', email='g@example.com', email_verified=True, display_name='Gee')
        self.assertCode('no_password', self.authority.change_password,
                        AccountCredential(grant.token), PASSWORD, 'a brand new phrase')

    def test_weaker_hash_is_upgraded_on_sign_in(self):
        self.register()
        stronger = self.open(identity.ScryptHasher(n=2 ** 9, r=8, p=1))
        stronger.sign_in_with_password('alice@example.com', PASSWORD)
        with self.db() as db:
            self.assertEqual(db.execute('SELECT n FROM account_passwords').fetchone()[0], 2 ** 9)
        stronger.sign_in_with_password('alice@example.com', PASSWORD)


class LoginThrottleTests(AccountTestCase):
    def fail(self, email='alice@example.com', times=1):
        for _ in range(times):
            self.assertCode('invalid_credentials', self.authority.sign_in_with_password, email, 'wrong password!')

    def test_lock_after_ten_failures_blocks_correct_password(self):
        self.register()
        self.fail(times=10)
        self.assertCode('login_throttled', self.authority.sign_in_with_password, 'alice@example.com', PASSWORD)
        self.now += 899
        self.assertCode('login_throttled', self.authority.sign_in_with_password, 'alice@example.com', PASSWORD)
        self.now += 1
        self.authority.sign_in_with_password('alice@example.com', PASSWORD)

    def test_success_resets_counter(self):
        self.register()
        self.fail(times=9)
        self.authority.sign_in_with_password('alice@example.com', PASSWORD)
        self.fail(times=9)
        self.authority.sign_in_with_password('alice@example.com', PASSWORD)

    def test_window_expiry_resets_counter(self):
        self.register()
        self.fail(times=9)
        self.now += 900
        self.fail(times=9)
        self.authority.sign_in_with_password('alice@example.com', PASSWORD)

    def test_unknown_email_is_throttled_the_same_way(self):
        self.fail('nobody@example.com', times=10)
        self.assertCode('login_throttled', self.authority.sign_in_with_password, 'nobody@example.com', PASSWORD)

    def test_throttle_is_per_email(self):
        self.register()
        self.register(email='bob@example.com', name='Bob')
        self.fail(times=10)
        self.authority.sign_in_with_password('bob@example.com', PASSWORD)

    def test_wrong_current_password_counts_toward_lock(self):
        grant = self.register()
        credential = AccountCredential(grant.token)
        for _ in range(10):
            self.assertCode('invalid_credentials', self.authority.change_password,
                            credential, 'not my password', 'a brand new phrase')
        self.assertCode('login_throttled', self.authority.change_password, credential, PASSWORD, 'a brand new phrase')
        self.assertCode('login_throttled', self.authority.sign_in_with_password, 'alice@example.com', PASSWORD)

    def test_throttle_rows_store_only_hashed_keys(self):
        self.fail('nobody@example.com')
        with self.db() as db:
            (key,) = db.execute('SELECT key FROM account_login_throttle').fetchone()
        self.assertEqual(key, identity.login_throttle_key('nobody@example.com'))


class VerifiedIdentityTests(AccountTestCase):
    def google(self, subject='sub-1', email='alice@gmail.com', verified=True, name='Alice'):
        return self.authority.sign_in_with_verified_identity(
            'google', subject, email=email, email_verified=verified, display_name=name)

    def test_first_sign_in_creates_then_reuses(self):
        first = self.google()
        self.assertTrue(first.created)
        again = self.google(email='alice.new@gmail.com')
        self.assertFalse(again.created)
        self.assertEqual(again.account_id, first.account_id)
        info = self.authority.authenticate_account(AccountCredential(again.token))
        self.assertEqual(info, AccountInfo(first.account_id, 'Alice', 'alice@gmail.com', True, ('google',)))

    def test_unverified_email_is_not_recorded_on_account(self):
        grant = self.google(verified=False)
        info = self.authority.authenticate_account(AccountCredential(grant.token))
        self.assertIsNone(info.email)
        self.assertFalse(info.email_verified)

    def test_never_links_to_password_account_with_same_email(self):
        squatter = self.register(email='alice@gmail.com')
        grant = self.google(email='alice@gmail.com')
        self.assertTrue(grant.created)
        self.assertNotEqual(grant.account_id, squatter.account_id)
        info = self.authority.authenticate_account(AccountCredential(grant.token))
        self.assertEqual(info.email, 'alice@gmail.com')
        self.assertTrue(info.email_verified)

    def test_second_account_with_same_verified_email_gets_no_email(self):
        self.google()
        second = self.google(subject='sub-2')
        self.assertIsNone(self.authority.authenticate_account(AccountCredential(second.token)).email)

    def test_input_validation(self):
        call = self.authority.sign_in_with_verified_identity
        base = {'email': 'a@gmail.com', 'email_verified': True, 'display_name': 'A'}
        self.assertCode('invalid_input', call, 'password', 'sub', **base)
        self.assertCode('invalid_input', call, 'facebook', 'sub', **base)
        self.assertCode('invalid_input', call, 'google', '', **base)
        self.assertCode('invalid_input', call, 'google', 'has space', **base)
        self.assertCode('invalid_input', call, 'google', 'x' * 256, **base)
        self.assertCode('invalid_input', call, 'google', 'sub', **{**base, 'email_verified': 1})
        self.assertCode('invalid_email', call, 'google', 'sub', **{**base, 'email': 'nope'})
        no_email = call('google', 'sub', **{**base, 'email': None})
        self.assertIsNone(self.authority.authenticate_account(AccountCredential(no_email.token)).email)


class MealMembershipTests(AccountTestCase):
    PEOPLE = (Participant('O', 'Olive', True), Participant('B', 'Bob'), Participant('C', 'Cara'))

    def test_bootstrap_binds_organizer_to_account(self):
        grant = self.register()
        account = AccountCredential(grant.token)
        boot = self.authority.bootstrap('meal-1', self.PEOPLE, account=account)
        self.assertEqual(self.authority.authenticate(account, 'meal-1'), ('O', True))
        snapshot = self.authority.snapshot(account, 'meal-1')
        self.assertEqual(snapshot, self.authority.snapshot(boot.sessions[0].credential, 'meal-1'))
        invitation = self.authority.issue_invitation(account, 'meal-1', 'B')
        self.assertEqual(invitation.participant_id, 'B')
        with self.db() as db:
            row = db.execute('SELECT account_id, participant_id, association_method, revoked '
                             'FROM account_meal_memberships').fetchone()
        self.assertEqual(row, (grant.account_id, 'O', 'creator', 0))

    def test_bootstrap_with_bad_account_creates_nothing(self):
        grant = self.register()
        self.authority.revoke_account_session(AccountCredential(grant.token))
        self.assertCode('invalid_session', self.authority.bootstrap, 'meal-1', self.PEOPLE,
                        account=AccountCredential(grant.token))
        self.assertFalse(self.authority.meal_exists('meal-1'))
        self.assertCode('invalid_session', self.authority.bootstrap, 'meal-1', self.PEOPLE, account='raw-token')
        self.assertFalse(self.authority.meal_exists('meal-1'))

    def test_guest_seat_binds_to_account(self):
        boot = self.authority.bootstrap('meal-1', self.PEOPLE)
        grant = self.register(email='bob@example.com', name='Bob')
        account = AccountCredential(grant.token)
        self.assertCode('invalid_session', self.authority.snapshot, account, 'meal-1')
        self.assertEqual(self.authority.bind_meal_membership(account, boot.sessions[1].credential, 'meal-1'), ('B', False))
        self.assertEqual(self.authority.authenticate(account, 'meal-1'), ('B', False))
        # Re-binding the same seat is idempotent; the guest session keeps working.
        self.assertEqual(self.authority.bind_meal_membership(account, boot.sessions[1].credential, 'meal-1'), ('B', False))
        self.assertEqual(self.authority.authenticate(boot.sessions[1].credential, 'meal-1'), ('B', False))
        self.assertCode('forbidden', self.authority.issue_invitation, account, 'meal-1', 'C')

    def test_organizer_seat_binds_with_organizer_session(self):
        boot = self.authority.bootstrap('meal-1', self.PEOPLE)
        account = AccountCredential(self.register().token)
        self.assertEqual(self.authority.bind_meal_membership(account, boot.sessions[0].credential, 'meal-1'), ('O', True))
        self.assertEqual(self.authority.authenticate(account, 'meal-1'), ('O', True))

    def test_one_account_spans_many_meals(self):
        account = AccountCredential(self.register().token)
        self.authority.bootstrap('meal-1', self.PEOPLE, account=account)
        other = self.authority.bootstrap('meal-2', self.PEOPLE)
        self.authority.bind_meal_membership(account, other.sessions[2].credential, 'meal-2')
        self.assertEqual(self.authority.authenticate(account, 'meal-1'), ('O', True))
        self.assertEqual(self.authority.authenticate(account, 'meal-2'), ('C', False))


if __name__ == '__main__':
    unittest.main()
