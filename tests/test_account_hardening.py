"""Account hardening (.scratch/account-phase4/SPEC.md §6, PR C).

Concurrent revocation: every thread opens its own Authority (its own SQLite
connection), as the threaded server does, and the threads are released together
with a ``threading.Barrier`` so the writes really contend. Each race repeats a few
rounds on a fresh account.

Failure injection: the automatic account link that follows an invitation redemption,
through the HTTP route."""
from contextlib import closing
import sqlite3
import threading
import time
import unittest

from settletable import accounts
from settletable.authority import AccountCredential, Authority, AuthorityError, Participant
from account_route_support import AccountRouteCase
from test_account_identity import FAST, PASSWORD, AccountTestCase

ROUNDS = 6
# Sign-in and password change do a read transaction and a password hash before their
# write, so a simultaneous start almost always lets the bare revocation commit first
# (in C3 the changer passes its read phase and is refused at the write's re-check).
# Odd rounds hold the revocation back this long so the other order is exercised too.
HOLD_BACK = 0.25
NEW_PASSWORD = 'another horse battery'


def run_together(open_authority, *jobs):
    """Run each job on its own thread with its own Authority, released by one barrier.

    SQLite connections belong to the thread that opened them, so each thread opens
    its Authority itself before the barrier. A job's result is its return value, or
    the ``AuthorityError`` code it raised."""
    barrier = threading.Barrier(len(jobs))
    results = [None] * len(jobs)
    failures = []

    def worker(index, job):
        authority = None
        try:
            authority = open_authority()
            barrier.wait(timeout=10)
            results[index] = job(authority)
        except AuthorityError as error:
            results[index] = error.code
        except BaseException as error:  # surfaced below, never swallowed
            failures.append(error)
        finally:
            if authority is not None:
                authority.close()

    # Daemon threads: a hung job fails the test below without keeping the process alive.
    threads = [threading.Thread(target=worker, args=(i, job), daemon=True) for i, job in enumerate(jobs)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
        if thread.is_alive():
            raise AssertionError('a racing thread did not finish')
    if failures:
        raise failures[0]
    return results


def held_back(job, round_number):
    """``job``, delayed on odd rounds so that the competing job usually commits first."""
    def run(authority):
        if round_number % 2:
            time.sleep(HOLD_BACK)
        return job(authority)
    return run


class ConcurrencyCase(AccountTestCase):
    def own(self):
        """A separate Authority (and connection); called on the racing thread itself."""
        return Authority(self.path, clock=lambda: self.now, password_hasher=FAST)

    def race(self, *jobs):
        return run_together(self.own, *jobs)

    def fresh_account(self, round_number, devices):
        email = f'racer{round_number}@example.com'
        first = self.authority.register_password_account(email, PASSWORD, 'Racer')
        tokens = [AccountCredential(first.token)]
        for _ in range(devices - 1):
            self.now += 1
            tokens.append(AccountCredential(self.authority.sign_in_with_password(email, PASSWORD).token))
        return email, tokens

    def alive(self, token):
        try:
            self.authority.authenticate_account(token)
            return True
        except AuthorityError as error:
            self.assertEqual(error.code, 'invalid_session')
            return False


class SignOutEverywhereVersusMealReads(ConcurrencyCase):
    """C1: once "sign out everywhere" commits, no read through the account succeeds.

    ``committed`` is set when the write call returns, just after the real COMMIT, so a
    read starting in that short gap is classed as "before" and is not checked (it may
    succeed or be refused); every read started after the flag is checked."""

    def test_reads_after_the_commit_are_refused(self):
        for round_number in range(ROUNDS):
            with self.subTest(round=round_number):
                meal_id = f'race-meal-{round_number}'
                _, (laptop, phone) = self.fresh_account(round_number, 2)
                self.authority.bootstrap(meal_id, (Participant('O', 'Olivia', True), Participant('B', 'Ben', False)),
                                         account=laptop)
                self.authority.snapshot(phone, meal_id)  # the seat opens on the other device too
                committed = threading.Event()
                reads = []  # (started_after_commit, outcome)

                def sign_out_everywhere(writer):
                    try:
                        return writer.revoke_all_account_sessions(laptop)
                    finally:
                        committed.set()

                def read_meal(reader):
                    deadline = time.monotonic() + 5
                    after_seen = 0
                    while after_seen < 5 and time.monotonic() < deadline:
                        started_after = committed.is_set()
                        try:
                            reader.snapshot(phone, meal_id)
                            reads.append((started_after, 'ok'))
                        except AuthorityError as error:
                            reads.append((started_after, error.code))
                        after_seen += started_after
                    return len(reads)

                revoked, _ = self.race(sign_out_everywhere, read_meal)
                self.assertEqual(revoked, 2)
                after = [outcome for started_after, outcome in reads if started_after]
                self.assertTrue(after, 'the reader never ran after the commit')
                self.assertEqual(set(after), {'invalid_session'}, reads)
                # Before the commit a read either succeeds or, if it raced the commit, is refused;
                # it is never anything else (no storage error, no partial state).
                self.assertTrue({outcome for _, outcome in reads} <= {'ok', 'invalid_session'}, reads)
                self.assertFalse(self.alive(laptop))
                self.assertFalse(self.alive(phone))


class SignOutOthersVersusNewSignIn(ConcurrencyCase):
    """C2: a sign-in racing "sign out other devices" never leaves the list and
    authentication disagreeing, and the device that pressed it survives."""

    def test_list_and_authentication_agree(self):
        outcomes = set()
        for round_number in range(ROUNDS):
            with self.subTest(round=round_number):
                email, (presser, other) = self.fresh_account(round_number, 2)

                def sign_in_third_device(authority):
                    return AccountCredential(authority.sign_in_with_password(email, PASSWORD).token)

                revoked, third = self.race(
                    held_back(lambda authority: authority.revoke_other_account_sessions(presser), round_number),
                    sign_in_third_device)
                self.assertIsInstance(third, AccountCredential, third)
                self.assertIn(revoked, (1, 2))
                self.assertTrue(self.alive(presser))
                self.assertFalse(self.alive(other))
                third_alive = self.alive(third)
                # The third device survives exactly when the sign-out committed first.
                self.assertEqual(third_alive, revoked == 1)
                listed = self.authority.list_account_sessions(presser)
                self.assertEqual(len(listed), 1 + third_alive)
                self.assertEqual([s.current for s in listed], [True] + [False] * third_alive)
                if third_alive:
                    self.assertEqual(sum(s.current for s in self.authority.list_account_sessions(third)), 1)
                outcomes.add(third_alive)
        self.assertEqual(outcomes, {True, False}, 'both orders should have been exercised')


class PasswordChangeVersusSignOutOthers(ConcurrencyCase):
    """C3: a password change on one device racing "sign out other devices" on another
    leaves exactly one of them signed in, and the password changed only if the
    changing device won."""

    def test_exactly_one_device_survives(self):
        outcomes = set()
        for round_number in range(ROUNDS):
            with self.subTest(round=round_number):
                email, (changer, presser, bystander) = self.fresh_account(round_number, 3)
                changed, revoked = self.race(
                    lambda authority: authority.change_password(changer, PASSWORD, NEW_PASSWORD),
                    held_back(lambda authority: authority.revoke_other_account_sessions(presser), round_number))
                self.assertIn(changed, (None, 'invalid_session'), changed)
                self.assertIn(revoked, (2, 'invalid_session'), revoked)
                survivors = [name for name, token in (('changer', changer), ('presser', presser))
                             if self.alive(token)]
                self.assertEqual(len(survivors), 1, (changed, revoked, survivors))
                self.assertFalse(self.alive(bystander))
                password_changed = changed is None
                self.assertEqual(survivors == ['changer'], password_changed, (changed, revoked))
                self.assertEqual(revoked == 2, not password_changed, (changed, revoked))
                # The password that works now is exactly the one the outcome says.
                works = NEW_PASSWORD if password_changed else PASSWORD
                fails = PASSWORD if password_changed else NEW_PASSWORD
                self.now += 1
                self.authority.sign_in_with_password(email, works)
                self.assertCode('invalid_credentials', self.authority.sign_in_with_password, email, fails)
                outcomes.add(password_changed)
        self.assertEqual(outcomes, {True, False}, 'both orders should have been exercised')


class AutomaticLinkFailureInjection(AccountRouteCase):
    """The redemption commits first; a failure while linking the seat to the account
    never undoes it, and the guest cookie stays as the fallback (SPEC §6)."""

    def setUp(self):
        super().setUp()
        self.organizer = self.browser()
        self.bootstrap(self.organizer)
        self.diner = self.browser()
        self.diner.register(email='dan@example.com', name='Dan')

    def redeem_with_failing_link(self, stage):
        authority = self.app.get_authority()  # the request runs on this thread
        original = authority.bind_meal_membership

        def bind_failing(*args, **kwargs):
            def hook(seen):
                if seen == stage:
                    raise OSError('injected')

            authority._failure_hook = hook
            try:
                return original(*args, **kwargs)
            finally:
                authority._failure_hook = None

        authority.bind_meal_membership = bind_failing
        try:
            return self.redeem(self.diner, self.invite(self.organizer, 'D1'))
        finally:
            del authority.bind_meal_membership

    def seat_rows(self):
        with closing(sqlite3.connect(self.db_path)) as db:
            return (db.execute('SELECT meal_id, participant_id, revoked FROM account_meal_memberships').fetchall(),
                    db.execute("SELECT meal_id, participant_id FROM account_audit_events "
                               "WHERE event='seat_linked'").fetchall())

    def test_failure_before_commit_links_nothing_and_keeps_the_guest_seat(self):
        response = self.redeem_with_failing_link('before_commit')
        self.assertEqual(response.status, 200)
        self.assertEqual((response.json['account_linked'], response.json['account_link_error']),
                         (False, 'storage_error'))
        self.assertNotIn('Max-Age=0', response.set_cookies['settletable_session'])
        self.assertEqual(self.seat_rows(), ([], []))
        guest_only = self.snapshot(self.diner, cookies={accounts.ACCOUNT_COOKIE: None})
        self.assertEqual(guest_only.json['current_participant_id'], 'D1')
        # The account can still save the seat later with the guest cookie it kept.
        self.assertEqual(self.diner.post('/api/meals/m1/associate-account').status, 200)
        self.assertEqual(self.seat_rows(), ([('m1', 'D1', 0)], [('m1', 'D1')]))

    def test_failure_after_commit_reports_uncertain_and_keeps_both(self):
        response = self.redeem_with_failing_link('after_commit')
        self.assertEqual(response.status, 200)
        self.assertEqual((response.json['account_linked'], response.json['account_link_error']),
                         (False, 'commit_uncertain'))
        self.assertNotIn('Max-Age=0', response.set_cookies['settletable_session'])
        # The link did commit: the membership and its audit row are both there.
        self.assertEqual(self.seat_rows(), ([('m1', 'D1', 0)], [('m1', 'D1')]))
        account_only = self.snapshot(self.diner, cookies={'settletable_session': None})
        self.assertEqual(account_only.json['current_participant_id'], 'D1')
        guest_only = self.snapshot(self.diner, cookies={accounts.ACCOUNT_COOKIE: None})
        self.assertEqual(guest_only.json['current_participant_id'], 'D1')


if __name__ == '__main__':
    unittest.main()
