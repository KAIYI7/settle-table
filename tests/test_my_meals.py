"""My Meals listing: authority and route tests (.scratch/my-meals/SPEC.md)."""
from contextlib import closing
from fractions import Fraction
from pathlib import Path
import json
import sqlite3
import tempfile
import unittest

from settletable import accounts, identity
from settletable.authority import (
    MY_MEALS_LIMIT, AccountCredential, AssignParticipantQuantity, Authority, AuthorityError, Finalize,
    Participant, Receipt, ReceiptItem, RecordContribution, RecordTransfer, ReplaceReceipt,
    ReverseContribution, ReviewReceipt, RevokeMembership, RevokeSession, SetOwnQuantity,
)

from account_route_support import AccountRouteCase

FAST = identity.ScryptHasher(n=2 ** 8, r=8, p=1)
PASSWORD = 'correct horse battery'


class MyMealsAuthorityCase(unittest.TestCase):
    def setUp(self):
        scratch = Path('.local/tests')
        scratch.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=scratch, ignore_cleanup_errors=True)
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'my-meals.sqlite'
        self.now = 10_000.0
        self.authority = Authority(self.path, clock=lambda: self.now, password_hasher=FAST)
        self.addCleanup(self.authority.close)
        self.alice = self.account('alice@example.com', 'Alice')
        self.bob = self.account('bob@example.com', 'Bob')

    def account(self, email, name):
        grant = self.authority.register_password_account(email, PASSWORD, name)
        return AccountCredential(grant.token)

    def db(self):
        return closing(sqlite3.connect(self.path))

    def meal(self, meal_id, organizer_account=None, diners=('B', 'C')):
        """Bootstrap a meal; the organizer seat is saved to ``organizer_account`` when given."""
        people = (Participant('O', 'Olivia', True),) + tuple(Participant(d, f'Diner {d}', False) for d in diners)
        result = self.authority.bootstrap(meal_id, people, account=organizer_account)
        self.now += 1
        return {g.participant_id: g.credential for g in result.sessions}

    def save(self, account, creds, meal_id, seat):
        self.authority.bind_meal_membership(account, creds[seat], meal_id)

    def listing(self, account):
        return self.authority.list_account_meals(account)

    def ids(self, account):
        return [m.meal_id for m in self.listing(account).meals]

    def assertCode(self, code, function, *args, **kwargs):
        with self.assertRaises(AuthorityError) as caught:
            function(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)

    def revision(self, cred, meal_id):
        return self.authority.snapshot(cred, meal_id).revision

    def finalize(self, cred, meal_id):
        """RM60 receipt, split O 1/2 and B 1/2, reviewed and finalized."""
        snap = self.authority.snapshot(cred, meal_id)
        receipt = Receipt(items=(ReceiptItem('i1', 'Pasta', Fraction(1), 6000),), subtotal_sen=6000, total_sen=6000)
        self.authority.apply(cred, meal_id, ReplaceReceipt('r1', snap.revision, snap.financial_revision, receipt))
        snap = self.authority.snapshot(cred, meal_id)
        item_rev = {i.item_id: i.item_revision for i in snap.items}['i1']
        self.authority.apply(cred, meal_id, SetOwnQuantity('q1', 'i1', Fraction(1, 2), item_rev, snap.financial_revision))
        snap = self.authority.snapshot(cred, meal_id)
        item_rev = {i.item_id: i.item_revision for i in snap.items}['i1']
        self.authority.apply(cred, meal_id, AssignParticipantQuantity(
            'q2', 'B', 'i1', Fraction(1, 2), item_rev, snap.financial_revision))
        snap = self.authority.snapshot(cred, meal_id)
        self.authority.apply(cred, meal_id, ReviewReceipt('rv', snap.revision, snap.financial_revision, snap.receipt_digest))
        snap = self.authority.snapshot(cred, meal_id)
        self.authority.apply(cred, meal_id, Finalize('fin', snap.revision, snap.financial_revision))


class ListingAuthorizationTests(MyMealsAuthorityCase):
    def test_lists_only_own_memberships(self):
        m1 = self.meal('m1', self.alice)
        self.save(self.bob, m1, 'm1', 'B')
        self.meal('m2', self.alice)
        self.meal('m3')  # nobody's
        self.assertEqual(self.ids(self.alice), ['m2', 'm1'])
        self.assertEqual(self.ids(self.bob), ['m1'])
        carol = self.account('carol@example.com', 'Carol')
        self.assertEqual(self.ids(carol), [])

    def test_role_and_names_come_from_participants(self):
        m1 = self.meal('m1', self.alice)
        self.save(self.bob, m1, 'm1', 'B')
        alice_meal = self.listing(self.alice).meals[0]
        bob_meal = self.listing(self.bob).meals[0]
        self.assertTrue(alice_meal.is_organizer)
        self.assertEqual((alice_meal.participant_id, alice_meal.participant_name), ('O', 'Olivia'))
        self.assertFalse(bob_meal.is_organizer)
        self.assertEqual((bob_meal.participant_id, bob_meal.participant_name), ('B', 'Diner B'))
        self.assertEqual(bob_meal.organizer_name, 'Olivia')
        self.assertEqual(bob_meal.people_count, 3)
        self.assertEqual(alice_meal.created_at, 10_000.0)
        # Role is never read from the membership row (M3).
        with self.db() as db, db:
            db.execute("UPDATE account_meal_memberships SET association_method='creator'")
        self.assertFalse(self.listing(self.bob).meals[0].is_organizer)

    def test_revoked_membership_and_removed_seat_are_hidden(self):
        m1 = self.meal('m1', self.alice)
        self.save(self.bob, m1, 'm1', 'B')
        self.authority.apply(m1['O'], 'm1', RevokeSession('rs', self.revision(m1['O'], 'm1'), 'B'))
        self.assertEqual(self.ids(self.bob), [])

        m2 = self.meal('m2', self.alice)
        self.save(self.bob, m2, 'm2', 'C')
        self.authority.apply(m2['O'], 'm2', RevokeMembership('rm', self.revision(m2['O'], 'm2'), 'C'))
        self.assertEqual(self.ids(self.bob), [])
        self.assertEqual(self.listing(self.alice).meals[0].people_count, 2)

    def test_inactive_participant_hidden_even_if_membership_row_survives(self):
        m1 = self.meal('m1', self.alice)
        self.save(self.bob, m1, 'm1', 'B')
        with self.db() as db, db:
            db.execute("UPDATE participants SET active=0 WHERE meal_id='m1' AND id='B'")
        self.assertEqual(self.ids(self.bob), [])

    def test_every_listed_meal_opens_with_the_account(self):
        for meal_id in ('m1', 'm2', 'm3'):
            creds = self.meal(meal_id, self.alice if meal_id != 'm2' else None)
            if meal_id == 'm2':
                self.save(self.alice, creds, 'm2', 'C')
        for meal in self.listing(self.alice).meals:
            seat, organizer = self.authority.authenticate(self.alice, meal.meal_id)
            self.assertEqual((seat, bool(organizer)), (meal.participant_id, meal.is_organizer))

    def test_invalid_sessions_are_rejected(self):
        self.meal('m1', self.alice)
        self.assertCode('invalid_session', self.authority.list_account_meals, AccountCredential('x' * 43))
        self.assertCode('invalid_session', self.authority.list_account_meals, AccountCredential('short'))
        self.assertCode('invalid_session', self.authority.list_account_meals, 'x' * 43)  # a meal credential type
        self.assertCode('invalid_session', self.authority.list_account_meals, None)

        self.authority.revoke_account_session(self.alice)
        self.assertCode('invalid_session', self.listing, self.alice)

        bob_again = AccountCredential(self.authority.sign_in_with_password('bob@example.com', PASSWORD).token)
        self.authority.revoke_all_account_sessions(bob_again)
        self.assertCode('invalid_session', self.listing, self.bob)

    def test_expired_session_and_suspended_account(self):
        self.meal('m1', self.alice)
        self.now += 2592000 + 1
        self.assertCode('invalid_session', self.listing, self.alice)

        carol = self.account('carol@example.com', 'Carol')
        with self.db() as db, db:
            db.execute("UPDATE accounts SET status='suspended' WHERE email='carol@example.com'")
        self.assertCode('invalid_session', self.listing, carol)

    def test_limit_validation(self):
        self.assertCode('invalid_input', self.authority.list_account_meals, self.alice, limit=0)
        self.assertCode('invalid_input', self.authority.list_account_meals, self.alice, limit=MY_MEALS_LIMIT + 1)
        self.assertCode('invalid_input', self.authority.list_account_meals, self.alice, limit=True)

    def test_listing_never_writes(self):
        m1 = self.meal('m1', self.alice)
        self.save(self.bob, m1, 'm1', 'B')
        with self.db() as db:
            before = db.execute('SELECT total_changes()').fetchone()
            dump_before = '\n'.join(db.iterdump())
        self.listing(self.alice)
        self.listing(self.bob)
        with self.db() as db:
            self.assertEqual('\n'.join(db.iterdump()), dump_before)
        self.assertIsNotNone(before)


class ListingContentTests(MyMealsAuthorityCase):
    def test_status_lifecycle_and_money(self):
        m1 = self.meal('m1', self.alice)
        self.save(self.bob, m1, 'm1', 'B')
        meal = self.listing(self.alice).meals[0]
        self.assertEqual((meal.status, meal.receipt_total_sen, meal.money), ('setup', None, None))

        snap = self.authority.snapshot(m1['O'], 'm1')
        receipt = Receipt(items=(ReceiptItem('i1', 'Pasta', Fraction(1), 6000),), subtotal_sen=6000, total_sen=6000)
        self.authority.apply(m1['O'], 'm1', ReplaceReceipt('r0', snap.revision, snap.financial_revision, receipt))
        meal = self.listing(self.alice).meals[0]
        self.assertEqual((meal.status, meal.receipt_total_sen, meal.money), ('splitting', 6000, None))

        self.finalize(m1['O'], 'm1')
        self.assert_matches_snapshot('m1', m1)
        alice_meal = self.listing(self.alice).meals[0]
        self.assertEqual(alice_meal.status, 'settling')
        self.assertEqual((alice_meal.money.share_sen, alice_meal.money.paid_sen, alice_meal.money.outstanding_sen),
                         (3000, 0, -3000))

        rev = self.revision(m1['O'], 'm1')
        self.authority.apply(m1['O'], 'm1', RecordContribution('p1', rev, 'O', 5000, 'card'))
        rev = self.revision(m1['O'], 'm1')
        result = self.authority.apply(m1['O'], 'm1', RecordContribution('p2', rev, 'B', 500, 'cash'))
        rev = self.revision(m1['O'], 'm1')
        # A reversed contribution never counts.
        self.authority.apply(m1['O'], 'm1', ReverseContribution('p2r', rev, result.contribution_id))
        rev = self.revision(m1['O'], 'm1')
        self.authority.apply(m1['O'], 'm1', RecordContribution('p3', rev, 'B', 1000, 'cash'))
        self.assert_matches_snapshot('m1', m1)
        bob_meal = self.listing(self.bob).meals[0]
        self.assertEqual((bob_meal.money.share_sen, bob_meal.money.paid_sen, bob_meal.money.outstanding_sen),
                         (3000, 1000, -2000))

        rev = self.revision(m1['O'], 'm1')
        self.authority.apply(m1['O'], 'm1', RecordTransfer('x1', rev, 'B', 'O', 800))
        self.assert_matches_snapshot('m1', m1)
        self.assertEqual(self.listing(self.bob).meals[0].money.outstanding_sen, -1200)
        self.assertEqual(self.listing(self.alice).meals[0].money.outstanding_sen, 1200)

        rev = self.revision(m1['O'], 'm1')
        self.authority.apply(m1['O'], 'm1', RecordTransfer('x2', rev, 'B', 'O', 1200, separate_payment=True))
        self.assert_matches_snapshot('m1', m1)
        for account in (self.alice, self.bob):
            meal = self.listing(account).meals[0]
            self.assertEqual(meal.status, 'settled')
            self.assertEqual(meal.money.outstanding_sen, 0)

    def test_unfunded_meal_is_not_settled(self):
        m1 = self.meal('m1', self.alice)
        self.finalize(m1['O'], 'm1')
        rev = self.revision(m1['O'], 'm1')
        self.authority.apply(m1['O'], 'm1', RecordContribution('p1', rev, 'O', 3000, 'card'))
        meal = self.listing(self.alice).meals[0]
        self.assertEqual(meal.money.outstanding_sen, 0)
        self.assertEqual(meal.status, 'settling')  # B's half is still unfunded

    def assert_matches_snapshot(self, meal_id, creds):
        snap = self.authority.snapshot(creds['O'], meal_id)
        balances = {b.participant_id: b for b in snap.settlement.outstanding_net_balances}
        funding = {b.participant_id: b for b in snap.funding.net_balances}
        for account in (self.alice, self.bob):
            for meal in self.listing(account).meals:
                if meal.meal_id != meal_id:
                    continue
                pid = meal.participant_id
                self.assertEqual(meal.money.outstanding_sen, balances[pid].outstanding_net_balance_sen)
                self.assertEqual(meal.money.share_sen, funding[pid].consumption_sen)
                self.assertEqual(meal.money.paid_sen, funding[pid].contributed_sen)
                self.assertEqual(meal.status == 'settled', snap.settlement.is_settled)

    def test_order_newest_first_and_cap(self):
        for i in range(MY_MEALS_LIMIT + 2):
            self.meal(f'meal-{i:03d}', self.alice, diners=())
        listing = self.listing(self.alice)
        self.assertTrue(listing.truncated)
        self.assertEqual(len(listing.meals), MY_MEALS_LIMIT)
        self.assertEqual(listing.meals[0].meal_id, f'meal-{MY_MEALS_LIMIT + 1:03d}')
        small = self.authority.list_account_meals(self.alice, limit=3)
        self.assertEqual([m.meal_id for m in small.meals], ['meal-101', 'meal-100', 'meal-099'])
        self.assertTrue(small.truncated)

    def test_exactly_limit_is_not_truncated(self):
        for i in range(3):
            self.meal(f'meal-{i}', self.alice, diners=())
        self.assertFalse(self.authority.list_account_meals(self.alice, limit=3).truncated)

    def test_saved_seat_without_known_creation_time_falls_back_to_saved_at(self):
        m1 = self.meal('m1', self.alice)
        self.meal('m2', self.alice)
        with self.db() as db, db:
            db.execute("DELETE FROM organizer_claims WHERE meal_id='m1'")
            db.execute("UPDATE account_meal_memberships SET associated_at=99999 WHERE meal_id='m1'")
        meals = self.listing(self.alice).meals
        self.assertEqual([m.meal_id for m in meals], ['m1', 'm2'])
        self.assertIsNone(meals[0].created_at)
        self.assertEqual(meals[0].saved_at, 99999)
        self.assertIsNotNone(m1)


class ListingIsolationTests(MyMealsAuthorityCase):
    """Review F3: one meal whose figures cannot be computed must not hide the others."""

    def test_unreadable_meal_is_listed_without_figures(self):
        self.meal('good', self.alice)
        for bad_state in ('{}', '{"calculation": {"consumption": []}, "receipt": null}', 'not json'):
            with self.subTest(state=bad_state):
                with self.db() as db, db:
                    db.execute('DELETE FROM account_meal_memberships WHERE meal_id=?', ('bad',))
                    db.execute('DELETE FROM organizer_claims WHERE meal_id=?', ('bad',))
                    db.execute('DELETE FROM sessions WHERE meal_id=?', ('bad',))
                    db.execute('DELETE FROM participants WHERE meal_id=?', ('bad',))
                    db.execute('DELETE FROM meals WHERE id=?', ('bad',))
                self.meal('bad', self.alice)
                with self.db() as db, db:
                    db.execute('UPDATE meals SET state=? WHERE id=?', (bad_state.encode('ascii'), 'bad'))
                meals = {m.meal_id: m for m in self.listing(self.alice).meals}
                self.assertEqual(set(meals), {'good', 'bad'})
                self.assertEqual(meals['good'].status, 'setup')
                self.assertEqual(meals['bad'].status, 'unavailable')
                self.assertIsNone(meals['bad'].money)
                self.assertTrue(meals['bad'].is_organizer)

    def test_storage_errors_still_fail_the_whole_read(self):
        self.meal('m1', self.alice)
        original = self.authority._account_meal

        def broken(row):
            raise sqlite3.OperationalError('disk I/O error')

        self.authority._account_meal = broken
        try:
            self.assertCode('storage_error', self.listing, self.alice)
        finally:
            self.authority._account_meal = original
        self.assertEqual(self.ids(self.alice), ['m1'])


class MyMealsRouteTests(AccountRouteCase):
    def signed_in(self, email='alice@example.com', name='Alice'):
        browser = self.browser()
        self.assertEqual(browser.register(email=email, name=name).status, 201)
        return browser

    def test_accounts_off_is_not_found_and_ignores_cookie(self):
        app = self.make_app(account_config=None)
        browser = self.browser(app)
        for cookies in (None, {accounts.ACCOUNT_COOKIE: 'x' * 43}):
            response = browser.get('/api/my-meals', cookies=cookies)
            self.assertEqual((response.status, response.error), (404, 'not_found'))
            self.assertNotIn(accounts.ACCOUNT_COOKIE, response.set_cookies)

    def test_signed_out_and_invalid_cookie(self):
        browser = self.browser()
        response = browser.get('/api/my-meals')
        self.assertEqual((response.status, response.error), (401, 'invalid_session'))
        for junk in ('x' * 43, 'short', '%00'):
            response = browser.get('/api/my-meals', cookies={accounts.ACCOUNT_COOKIE: junk})
            self.assertEqual((response.status, response.error), (401, 'invalid_session'))
            self.assertIn('Max-Age=0', response.set_cookies[accounts.ACCOUNT_COOKIE])

    def test_head_never_reaches_private_data_when_signed_in(self):
        alice = self.signed_in()
        self.assertEqual(alice.get('/api/my-meals').status, 200)
        for path in ('/api/my-meals', '/api/auth/session', '/api/auth/sessions'):
            self.assertEqual(alice.request('HEAD', path).status, 404, path)

    def test_bearer_requests_are_guest_only(self):
        alice = self.signed_in()
        self.bootstrap(alice)
        bearer = alice.get('/api/my-meals', headers={'HTTP_AUTHORIZATION': 'Bearer ' + 'y' * 43})
        self.assertEqual((bearer.status, bearer.error), (401, 'invalid_session'))
        self.assertEqual(alice.get('/api/my-meals').status, 200)

    def test_valid_guest_bearer_with_valid_account_cookie_is_401(self):
        alice = self.signed_in()
        response = self.bootstrap(alice)
        guest = response.json['sessions'][0]['credential']
        self.assertIsNotNone(alice.account)
        bearer = alice.get('/api/my-meals', headers={'HTTP_AUTHORIZATION': 'Bearer ' + guest})
        self.assertEqual((bearer.status, bearer.error), (401, 'invalid_session'))
        self.assertNotIn(accounts.ACCOUNT_COOKIE, bearer.set_cookies)
        self.assertEqual(alice.get('/api/my-meals').status, 200)

    def test_suspended_account_is_401_and_clears_cookie(self):
        alice = self.signed_in()
        self.bootstrap(alice)
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("UPDATE accounts SET status='suspended'")
        response = alice.get('/api/my-meals')
        self.assertEqual((response.status, response.error), (401, 'invalid_session'))
        self.assertIn('Max-Age=0', response.set_cookies[accounts.ACCOUNT_COOKIE])
        self.assertIsNone(alice.account)

    def test_other_methods_are_not_found(self):
        alice = self.signed_in()
        self.assertEqual(alice.post('/api/my-meals', {}).status, 404)
        self.assertEqual(alice.request('DELETE', '/api/my-meals').status, 404)

    def test_lists_signed_in_bootstrap_and_redeem(self):
        alice = self.signed_in()
        self.bootstrap(alice)  # signed-in bootstrap saves the organizer seat
        bob = self.signed_in('bob@example.com', 'Bob')
        token = self.invite(alice, 'D1')
        self.assertEqual(self.redeem(bob, token).status, 200)
        response = bob.get('/api/my-meals')
        self.assertEqual(response.status, 200, response.json)
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        self.assertFalse(response.json['truncated'])
        [meal] = response.json['meals']
        self.assertEqual(meal['meal_id'], 'm1')
        self.assertEqual((meal['participant_id'], meal['participant_name'], meal['is_organizer']),
                         ('D1', 'Diner D1', False))
        self.assertEqual(meal['organizer_name'], 'Olivia')
        self.assertEqual(meal['status'], 'setup')
        self.assertIsNone(meal['money'])
        self.assertEqual(set(meal), {
            'meal_id', 'participant_id', 'participant_name', 'is_organizer', 'organizer_name',
            'people_count', 'created_at', 'saved_at', 'status', 'receipt_total_sen', 'money'})
        [alice_meal] = alice.get('/api/my-meals').json['meals']
        self.assertTrue(alice_meal['is_organizer'])

    def test_no_secrets_in_response(self):
        alice = self.signed_in()
        self.bootstrap(alice)
        response = alice.get('/api/my-meals')
        body = response.body.decode('utf-8')
        self.assertNotIn(alice.account, body)
        for word in ('token', 'credential', 'verifier', 'claim', 'account_id', 'acct_', 'email'):
            self.assertNotIn(word, body.lower())

    def test_accounts_never_see_each_others_meals(self):
        alice = self.signed_in()
        self.bootstrap(alice, 'alice-meal')
        bob = self.signed_in('bob@example.com', 'Bob')
        self.bootstrap(bob, 'bob-meal')
        self.assertEqual([m['meal_id'] for m in alice.get('/api/my-meals').json['meals']], ['alice-meal'])
        self.assertEqual([m['meal_id'] for m in bob.get('/api/my-meals').json['meals']], ['bob-meal'])
        # Parameters that try to name another account or meal are ignored.
        for query in ('?account=bob', '?meal_id=bob-meal', '?account_id=x&limit=1000'):
            ids = [m['meal_id'] for m in alice.get('/api/my-meals' + query).json['meals']]
            self.assertEqual(ids, ['alice-meal'])
        # Bob's guest cookie for his own meal does not leak it into Alice's list.
        response = alice.get('/api/my-meals', cookies={'settletable_session': 'z' * 43})
        self.assertEqual([m['meal_id'] for m in response.json['meals']], ['alice-meal'])

    def test_guest_only_seat_is_not_listed_until_saved(self):
        organizer = self.browser()
        self.bootstrap(organizer)  # a guest meal: nobody signed in
        token = self.invite(organizer, 'D1')
        bob = self.browser()
        self.assertEqual(self.redeem(bob, token).status, 200)  # guest seat, not signed in
        self.assertTrue(bob.guest)
        self.assertEqual(bob.register(email='bob@example.com', name='Bob').status, 201)
        self.assertEqual(bob.get('/api/my-meals').json['meals'], [])
        self.assertEqual(bob.post('/api/meals/m1/associate-account', {}).status, 200)
        self.assertEqual([m['meal_id'] for m in bob.get('/api/my-meals').json['meals']], ['m1'])

    def test_listing_leaves_guest_cookie_alone(self):
        organizer = self.browser()
        self.bootstrap(organizer)
        token = self.invite(organizer, 'D1')
        bob = self.browser()
        self.redeem(bob, token)
        guest = bob.guest
        bob.register(email='bob@example.com', name='Bob')
        response = bob.get('/api/my-meals')
        self.assertNotIn('settletable_session', response.set_cookies)
        self.assertEqual(bob.guest, guest)

    def test_sign_out_and_sign_out_everywhere_end_access(self):
        alice = self.signed_in()
        self.bootstrap(alice)
        token = alice.account
        self.assertEqual(alice.post('/api/auth/logout', {}).status, 200)
        response = alice.get('/api/my-meals', cookies={accounts.ACCOUNT_COOKIE: token})
        self.assertEqual(response.status, 401)

        alice.login()
        other = self.browser()
        other.login()
        self.assertEqual(other.get('/api/my-meals').status, 200)
        self.assertEqual(alice.post('/api/auth/logout-all', {}).status, 200)
        self.assertEqual(other.get('/api/my-meals').status, 401)

    def test_organizer_removal_hides_meal_from_diner(self):
        alice = self.signed_in()
        self.bootstrap(alice)
        bob = self.signed_in('bob@example.com', 'Bob')
        self.redeem(bob, self.invite(alice, 'D1'))
        self.assertEqual(len(bob.get('/api/my-meals').json['meals']), 1)
        snap = self.snapshot(alice).json
        response = alice.post('/api/meals/m1/apply', {
            'kind': 'RevokeMembership', 'command_id': 'rm-1', 'expected_revision': snap['revision'],
            'participant_id': 'D1'})
        self.assertEqual(response.status, 200, response.json)
        self.assertEqual(bob.get('/api/my-meals').json['meals'], [])
        self.assertEqual(self.snapshot(bob).status, 401)

    def test_listed_meals_open_and_switch_without_reauth(self):
        alice = self.signed_in()
        self.bootstrap(alice, 'meal-a')
        self.bootstrap(alice, 'meal-b')
        listed = [m['meal_id'] for m in alice.get('/api/my-meals').json['meals']]
        self.assertEqual(sorted(listed), ['meal-a', 'meal-b'])
        for meal_id in listed + listed:
            response = self.snapshot(alice, meal_id)
            self.assertEqual(response.status, 200, response.json)
            self.assertTrue(response.json['account_seat'])


if __name__ == '__main__':
    unittest.main()
