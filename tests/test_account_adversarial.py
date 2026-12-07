"""Adversarial tests for the account identity foundation (.scratch/account-identity/SPEC.md §6)."""
import threading
import unittest

from settletable import identity
from settletable.authority import (
    AccountCredential, Authority, Participant, RevokeMembership, RevokeSession,
)
from test_account_identity import FAST, PASSWORD, AccountTestCase


class AccountAdversarialTests(AccountTestCase):
    PEOPLE = (Participant('O', 'Olive', True), Participant('B', 'Bob'), Participant('C', 'Cara'))

    def setUp(self):
        super().setUp()
        self.boot = self.authority.bootstrap('meal-1', self.PEOPLE)
        self.org = self.boot.sessions[0].credential
        self.bob_guest = self.boot.sessions[1].credential
        self.bob = self.register(email='bob@example.com', name='Bob')
        self.bob_account = AccountCredential(self.bob.token)

    def revision(self):
        return self.authority.snapshot(self.org, 'meal-1').revision

    # I2: token domains never cross.
    def test_account_token_is_not_a_meal_credential(self):
        self.authority.bind_meal_membership(self.bob_account, self.bob_guest, 'meal-1')
        self.assertCode('invalid_session', self.authority.snapshot, self.bob.token, 'meal-1')
        self.assertCode('invalid_session', self.authority.authenticate_account, AccountCredential(self.bob_guest))
        self.assertCode('invalid_session', self.authority.snapshot, AccountCredential(self.bob_guest), 'meal-1')
        self.assertCode('invalid_session', self.authority.authenticate_account, self.bob.token)
        for junk in ('', 'x' * 43 + '=', 'a' * 42, None, 7):
            self.assertCode('invalid_session', self.authority.authenticate_account, AccountCredential(junk))

    # I3: membership, participant and account state are all required.
    def test_no_membership_means_no_access(self):
        self.assertCode('invalid_session', self.authority.snapshot, self.bob_account, 'meal-1')
        self.authority.bind_meal_membership(self.bob_account, self.bob_guest, 'meal-1')
        self.authority.bootstrap('meal-2', self.PEOPLE)
        self.assertCode('invalid_session', self.authority.snapshot, self.bob_account, 'meal-2')
        self.assertCode('invalid_session', self.authority.snapshot, self.bob_account, 'meal-404')

    def test_suspended_account_is_locked_out_everywhere(self):
        self.authority.bind_meal_membership(self.bob_account, self.bob_guest, 'meal-1')
        with self.db() as db:
            db.execute("UPDATE accounts SET status='suspended' WHERE id=?", (self.bob.account_id,))
            db.commit()
        self.assertCode('invalid_session', self.authority.authenticate_account, self.bob_account)
        self.assertCode('invalid_session', self.authority.snapshot, self.bob_account, 'meal-1')
        self.assertCode('invalid_credentials', self.authority.sign_in_with_password, 'bob@example.com', PASSWORD)
        self.assertCode('invalid_session', self.authority.revoke_all_account_sessions, self.bob_account)

    def test_expired_account_session_cannot_reach_meal(self):
        grant = self.register(email='cara@example.com', name='Cara', session_ttl=300)
        account = AccountCredential(grant.token)
        self.authority.bind_meal_membership(account, self.boot.sessions[2].credential, 'meal-1')
        self.now += 300
        self.assertCode('invalid_session', self.authority.snapshot, account, 'meal-1')

    # I6: organizer revocation reaches the account seat.
    def test_revoke_session_also_revokes_account_seat(self):
        self.authority.bind_meal_membership(self.bob_account, self.bob_guest, 'meal-1')
        self.authority.apply(self.org, 'meal-1', RevokeSession('rs-1', self.revision(), 'B'))
        self.assertCode('invalid_session', self.authority.snapshot, self.bob_account, 'meal-1')
        self.assertCode('invalid_session', self.authority.bind_meal_membership,
                        self.bob_account, self.bob_guest, 'meal-1')

    def test_revoke_session_counts_account_only_seat(self):
        self.authority.bind_meal_membership(self.bob_account, self.bob_guest, 'meal-1')
        with self.db() as db:
            db.execute("UPDATE sessions SET revoked=1 WHERE meal_id='meal-1' AND participant_id='B'")
            db.commit()
        self.authority.snapshot(self.bob_account, 'meal-1')
        self.authority.apply(self.org, 'meal-1', RevokeSession('rs-2', self.revision(), 'B'))
        self.assertCode('invalid_session', self.authority.snapshot, self.bob_account, 'meal-1')

    def test_revoke_membership_also_revokes_account_seat(self):
        self.authority.bind_meal_membership(self.bob_account, self.bob_guest, 'meal-1')
        self.authority.apply(self.org, 'meal-1', RevokeMembership('rm-1', self.revision(), 'B'))
        self.assertCode('invalid_session', self.authority.snapshot, self.bob_account, 'meal-1')

    def test_organizer_account_can_revoke_diners(self):
        organizer = AccountCredential(self.register(email='olive@example.com', name='Olive').token)
        self.authority.bind_meal_membership(organizer, self.org, 'meal-1')
        self.authority.apply(organizer, 'meal-1', RevokeSession('rs-3', self.revision(), 'B'))
        self.assertCode('invalid_session', self.authority.snapshot, self.bob_guest, 'meal-1')

    def test_reissued_seat_can_be_rebound(self):
        self.authority.bind_meal_membership(self.bob_account, self.bob_guest, 'meal-1')
        self.authority.apply(self.org, 'meal-1', RevokeSession('rs-4', self.revision(), 'B'))
        invite = self.authority.issue_invitation(self.org, 'meal-1', 'B')
        fresh = self.authority.redeem_invitation(invite.token, 'meal-1')
        # A different account may take the seat the organizer revoked and re-issued.
        mallory = AccountCredential(self.register(email='m@example.com', name='M').token)
        self.assertEqual(self.authority.bind_meal_membership(mallory, fresh.credential, 'meal-1'), ('B', False))
        self.assertCode('invalid_session', self.authority.snapshot, self.bob_account, 'meal-1')
        with self.db() as db:
            rows = db.execute("SELECT account_id FROM account_meal_memberships WHERE meal_id='meal-1'").fetchall()
        self.assertEqual(rows, [(self.authority.authenticate_account(mallory).account_id,)])

    # I4 / I5: possession only, one seat each way.
    def test_cannot_take_a_live_seat_bound_to_another_account(self):
        self.authority.bind_meal_membership(self.bob_account, self.bob_guest, 'meal-1')
        mallory = AccountCredential(self.register(email='m@example.com', name='M').token)
        self.assertCode('membership_conflict', self.authority.bind_meal_membership, mallory, self.bob_guest, 'meal-1')
        self.assertEqual(self.authority.authenticate(self.bob_account, 'meal-1'), ('B', False))

    def test_one_account_cannot_hold_two_seats(self):
        self.authority.bind_meal_membership(self.bob_account, self.bob_guest, 'meal-1')
        self.assertCode('membership_conflict', self.authority.bind_meal_membership,
                        self.bob_account, self.boot.sessions[2].credential, 'meal-1')

    def test_binding_requires_matching_live_guest_session(self):
        other = self.authority.bootstrap('meal-2', self.PEOPLE)
        self.assertCode('invalid_session', self.authority.bind_meal_membership,
                        self.bob_account, other.sessions[1].credential, 'meal-1')
        self.assertCode('invalid_session', self.authority.bind_meal_membership,
                        self.bob_account, 'A' * 43, 'meal-1')
        self.assertCode('invalid_session', self.authority.bind_meal_membership,
                        self.bob_account, AccountCredential(self.bob.token), 'meal-1')
        self.assertCode('invalid_session', self.authority.bind_meal_membership,
                        self.bob.token, self.bob_guest, 'meal-1')
        self.now += 3600
        self.assertCode('invalid_session', self.authority.bind_meal_membership,
                        self.bob_account, self.bob_guest, 'meal-1')
        with self.db() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM account_meal_memberships').fetchone()[0], 0)

    # Review finding 1: every re-key path evicts the bound account (SPEC I6).
    def test_reinvitation_evicts_bound_account(self):
        thief = AccountCredential(self.register(email='t@example.com', name='T').token)
        self.authority.bind_meal_membership(thief, self.bob_guest, 'meal-1')
        invite = self.authority.issue_invitation(self.org, 'meal-1', 'B')
        fresh = self.authority.redeem_invitation(invite.token, 'meal-1')
        self.assertCode('invalid_session', self.authority.snapshot, thief, 'meal-1')
        self.assertEqual(self.authority.bind_meal_membership(self.bob_account, fresh.credential, 'meal-1'), ('B', False))

    def test_join_request_claim_evicts_bound_account(self):
        thief = AccountCredential(self.register(email='t@example.com', name='T').token)
        self.authority.bind_meal_membership(thief, self.bob_guest, 'meal-1')
        request_id, token, _, _ = self.authority.create_join_request('meal-1', 'Bob')
        self.authority.review_join_request(self.org, 'meal-1', request_id, 'approve')
        fresh = self.authority.claim_join_request('meal-1', request_id, token)
        self.assertCode('invalid_session', self.authority.snapshot, thief, 'meal-1')
        self.assertEqual(self.authority.bind_meal_membership(self.bob_account, fresh.credential, 'meal-1'), ('B', False))

    def test_organizer_recovery_evicts_account_bound_to_organizer_seat(self):
        thief = AccountCredential(self.register(email='t@example.com', name='T').token)
        self.assertEqual(self.authority.bind_meal_membership(thief, self.org, 'meal-1'), ('O', True))
        claim = self.authority.issue_organizer_claim('meal-1')
        recovered = self.authority.claim_organizer_session(claim.token, 'meal-1')
        self.assertCode('invalid_session', self.authority.snapshot, thief, 'meal-1')
        olive = AccountCredential(self.register(email='olive@example.com', name='Olive').token)
        self.assertEqual(self.authority.bind_meal_membership(olive, recovered.credential, 'meal-1'), ('O', True))
        self.assertCode('membership_conflict', self.authority.bind_meal_membership, thief, recovered.credential, 'meal-1')

    def test_rekey_lets_the_same_account_rebind(self):
        self.authority.bind_meal_membership(self.bob_account, self.bob_guest, 'meal-1')
        invite = self.authority.issue_invitation(self.org, 'meal-1', 'B')
        fresh = self.authority.redeem_invitation(invite.token, 'meal-1')
        self.assertCode('invalid_session', self.authority.snapshot, self.bob_account, 'meal-1')
        self.authority.bind_meal_membership(self.bob_account, fresh.credential, 'meal-1')
        self.assertEqual(self.authority.authenticate(self.bob_account, 'meal-1'), ('B', False))

    # Review findings 2 and 7: unknown emails spend a hash; bad parameters fail safely.
    def test_unknown_email_runs_dummy_hash(self):
        calls = []

        class CountingHasher(identity.ScryptHasher):
            def verify(inner, password, stored):
                calls.append(stored)
                return super().verify(password, stored)

        counting = self.open(CountingHasher(n=2 ** 8, r=8, p=1))
        self.assertCode('invalid_credentials', counting.sign_in_with_password, 'nobody@example.com', PASSWORD)
        self.assertEqual(len(calls), 1)

    def test_tampered_password_row_fails_closed(self):
        for column, value in (('n', 2 ** 20), ('r', 33), ('n', 'x'), ('salt', 'text'), ('hash', b'short')):
            with self.subTest(column=column):
                with self.db() as db:
                    db.execute(f'UPDATE account_passwords SET {column}=?', (value,))
                    db.commit()
                self.assertCode('invalid_credentials', self.authority.sign_in_with_password, 'bob@example.com', PASSWORD)
                self.authority.close()
                self.authority = self.open()
                self.authority.close()
                with self.db() as db:
                    db.execute('DELETE FROM account_login_throttle')
                    db.execute('DELETE FROM account_passwords')
                    db.execute('DELETE FROM account_sessions')
                    db.execute('DELETE FROM account_identities')
                    db.execute('DELETE FROM accounts')
                    db.commit()
                self.authority = self.open()
                self.register(email='bob@example.com', name='Bob')

    def test_hasher_busy_when_saturated(self):
        hasher = identity.ScryptHasher(n=2 ** 8, r=8, p=1, wait_seconds=0.01)
        held = [identity.ScryptHasher._gate.acquire() for _ in range(2)]
        try:
            busy = self.open(hasher)
            self.assertCode('busy', busy.register_password_account, 'c@example.com', PASSWORD, 'C')
        finally:
            for _ in held:
                identity.ScryptHasher._gate.release()

    # Review finding 4: a concurrent rehash of the same password is not "stale".
    def test_concurrent_rehash_does_not_void_login(self):
        path, clock = self.path, (lambda: self.now)

        class RehashRace(identity.ScryptHasher):
            fired = False

            def verify(inner, password, stored):
                ok = super().verify(password, stored)
                if not RehashRace.fired:
                    RehashRace.fired = True
                    rival = Authority(path, clock=clock, password_hasher=identity.ScryptHasher(n=2 ** 9, r=8, p=1))
                    try:
                        rival.sign_in_with_password('bob@example.com', PASSWORD)
                    finally:
                        rival.close()
                return ok

        racing = self.open(RehashRace(n=2 ** 9, r=8, p=1))
        racing.sign_in_with_password('bob@example.com', PASSWORD)
        with self.db() as db:
            self.assertEqual(db.execute('SELECT n, version FROM account_passwords').fetchone(), (2 ** 9, 1))

    # Review finding 5: a lock set mid-flight blocks change_password.
    def test_lock_set_during_change_password_blocks_it(self):
        path, clock = self.path, (lambda: self.now)

        class LockRace(identity.ScryptHasher):
            fired = False

            def verify(inner, password, stored):
                ok = super().verify(password, stored)
                if not LockRace.fired:
                    LockRace.fired = True
                    rival = Authority(path, clock=clock, password_hasher=FAST)
                    try:
                        for _ in range(10):
                            try:
                                rival.sign_in_with_password('bob@example.com', 'wrong password!')
                            except Exception:
                                pass
                    finally:
                        rival.close()
                return ok

        racing = self.open(LockRace(n=2 ** 8, r=8, p=1))
        self.assertCode('login_throttled', racing.change_password, self.bob_account, PASSWORD, 'a brand new phrase')
        self.now += 900
        self.authority.sign_in_with_password('bob@example.com', PASSWORD)

    # I7: rotation stays guest-only.
    def test_rotate_session_rejects_account_credentials(self):
        self.authority.bind_meal_membership(self.bob_account, self.bob_guest, 'meal-1')
        self.assertCode('invalid_session', self.authority.rotate_session, self.bob_account, 'meal-1')
        self.assertEqual(self.authority.authenticate(self.bob_guest, 'meal-1'), ('B', False))

    # I1: secrets never persist or print.
    def test_no_plaintext_secrets_at_rest_or_in_repr(self):
        self.authority.bind_meal_membership(self.bob_account, self.bob_guest, 'meal-1')
        self.assertNotIn(self.bob.token, repr(self.bob))
        self.assertNotIn(self.bob.token, repr(self.bob_account))
        self.authority.close()
        raw = b''.join(p.read_bytes() for p in self.path.parent.glob('accounts.sqlite*'))
        for secret in (self.bob.token, PASSWORD):
            self.assertNotIn(secret.encode(), raw)
        with self.db() as db:
            stored = db.execute('SELECT verifier FROM account_sessions').fetchone()[0]
        self.assertEqual(stored, identity.account_session_verifier(self.bob.token))

    # I9: a password change between read and write voids the in-flight login.
    def test_password_change_during_login_rejects_it(self):
        path = self.path
        clock = lambda: self.now

        class RacingHasher(identity.ScryptHasher):
            fired = False

            def verify(inner, password, stored):
                ok = super().verify(password, stored)
                if not RacingHasher.fired:
                    RacingHasher.fired = True
                    rival = Authority(path, clock=clock, password_hasher=FAST)
                    try:
                        token = rival.sign_in_with_password('bob@example.com', PASSWORD).token
                        rival.change_password(AccountCredential(token), PASSWORD, 'another long phrase')
                    finally:
                        rival.close()
                return ok

        racing = self.open(RacingHasher(n=2 ** 8, r=8, p=1))
        self.assertCode('invalid_credentials', racing.sign_in_with_password, 'bob@example.com', PASSWORD)
        racing.sign_in_with_password('bob@example.com', 'another long phrase')

    def test_concurrent_registrations_yield_one_account(self):
        results = []
        barrier = threading.Barrier(4)

        def attempt():
            authority = Authority(self.path, clock=lambda: self.now, password_hasher=FAST)
            try:
                barrier.wait()
                authority.register_password_account('race@example.com', PASSWORD, 'Racer')
                results.append('ok')
            except Exception as error:
                results.append(getattr(error, 'code', repr(error)))
            finally:
                authority.close()

        threads = [threading.Thread(target=attempt) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(results.count('ok'), 1, results)
        self.assertTrue(set(results) <= {'ok', 'account_exists', 'busy'}, results)
        with self.db() as db:
            self.assertEqual(db.execute(
                "SELECT COUNT(*) FROM account_identities WHERE provider_subject='race@example.com'").fetchone()[0], 1)

    def test_calculation_module_untouched(self):
        import hashlib
        import subprocess
        base = subprocess.run(['git', 'show', 'origin/main:settletable/calculation.py'],
                              capture_output=True, check=False).stdout
        if not base:
            self.skipTest('origin/main not available')
        with open('settletable/calculation.py', 'rb') as handle:
            current = handle.read().replace(b'\r\n', b'\n')
        self.assertEqual(hashlib.sha256(current).hexdigest(),
                         hashlib.sha256(base.replace(b'\r\n', b'\n')).hexdigest())


if __name__ == '__main__':
    unittest.main()
