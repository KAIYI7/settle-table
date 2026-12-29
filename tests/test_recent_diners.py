"""Recent diners: names suggested on the create-meal form (.scratch/recent-diners/SPEC.md)."""
from contextlib import closing
import sqlite3
import unicodedata

from settletable import accounts
from settletable.authority import (
    HIDDEN_DINERS_LIMIT, RECENT_DINERS_LIMIT, AccountCredential, Participant, RevokeMembership, RevokeSession,
    removed_diner_name,
)

from account_route_support import AccountRouteCase, PASSWORD, public_gate
from test_my_meals import MyMealsAuthorityCase


class RecentDinersAuthorityCase(MyMealsAuthorityCase):
    def dine(self, meal_id, *names, account=None, organizer='Olivia'):
        """A meal organized by ``account`` (Alice unless given) with diners D1, D2... called ``names``."""
        people = (Participant('O', organizer, True),) + tuple(
            Participant(f'D{i}', name, False) for i, name in enumerate(names, 1))
        result = self.authority.bootstrap(meal_id, people, account=account or self.alice)
        self.now += 1
        return {g.participant_id: g.credential for g in result.sessions}

    def names(self, account=None):
        return list(self.authority.list_recent_diners(account or self.alice).names)

    def hidden(self, account=None):
        return list(self.authority.list_recent_diners(account or self.alice).hidden)

    def rows(self, sql, *args):
        with self.db() as db:
            return db.execute(sql, args).fetchall()


class WhichNamesTests(RecentDinersAuthorityCase):
    def test_empty_without_saved_meals(self):
        self.meal('m1')  # nobody's
        self.assertEqual((self.names(), self.hidden()), ([], []))

    def test_only_own_meals_and_never_the_own_seat(self):
        m1 = self.dine('m1', 'Bob', 'Cara')
        self.dine('m2', 'Dev', account=self.bob, organizer='Bobby')
        self.save(self.bob, m1, 'm1', 'D1')
        self.assertEqual(sorted(self.names()), ['Bob', 'Cara'])
        self.assertEqual(sorted(self.names(self.bob)), ['Cara', 'Dev', 'Olivia'])  # the organizer counts too
        self.assertEqual(self.names(self.account('new@example.com', 'New')), [])

    def test_own_seat_is_excluded_by_seat_and_not_by_name(self):
        self.dine('m1', 'Bob', organizer='Alex')
        self.dine('m2', 'Alex', organizer='Alexandra')
        self.assertEqual(self.names(), ['Alex', 'Bob'])

    def test_seat_the_account_lost(self):
        m1 = self.dine('m1', 'Bob', 'Cara')
        self.save(self.bob, m1, 'm1', 'D1')
        self.authority.apply(m1['O'], 'm1', RevokeSession('rs', self.revision(m1['O'], 'm1'), 'D1'))
        self.assertEqual(self.names(self.bob), [])
        m2 = self.dine('m2', 'Bob', 'Cara')
        self.save(self.bob, m2, 'm2', 'D1')
        self.assertEqual(sorted(self.names(self.bob)), ['Cara', 'Olivia'])
        with self.db() as db, db:  # the membership row alone is not enough
            db.execute("UPDATE participants SET active=0 WHERE meal_id='m2' AND id='D1'")
        self.assertEqual(self.names(self.bob), [])

    def test_removed_people_are_left_out(self):
        m1 = self.dine('m1', 'Bob', 'Cara')
        self.authority.apply(m1['O'], 'm1', RevokeMembership('rm', self.revision(m1['O'], 'm1'), 'D2'))
        self.assertEqual(self.names(), ['Bob'])

    def test_erased_names_are_left_out(self):
        self.dine('m1', removed_diner_name('D1'), 'Bob')
        self.assertEqual(self.names(), ['Bob'])

    def test_same_name_in_another_case_form_or_spacing_is_one_entry(self):
        self.dine('m1', 'josé  tan')
        self.dine('m2', unicodedata.normalize('NFD', 'JOSÉ TAN'))
        self.dine('m3', '  José Tan ')
        self.dine('m4', 'Ｂｏｂ')
        self.dine('m5', 'Bob')
        self.assertEqual(self.names(), ['José Tan', 'Bob'])  # three meals beat two; newest spelling

    def test_similar_names_stay_apart(self):
        self.dine('m1', 'Bob', 'Bobby', 'Jose', 'José')
        self.assertEqual(len(self.names()), 4)

    def test_most_shared_meals_then_most_recent(self):
        self.dine('m1', 'Often', 'Old')
        self.dine('m2', 'Often', 'Middle')
        self.dine('m3', 'New')
        self.assertEqual(self.names(), ['Often', 'New', 'Middle', 'Old'])

    def test_recent_means_the_meal_and_not_when_it_was_saved(self):
        old = self.meal('m1', diners=('B',))
        self.dine('m2', 'New')
        self.save(self.alice, old, 'm1', 'B')
        self.assertEqual(self.names(), ['New', 'Olivia'])

    def test_two_people_of_one_name_in_one_meal_count_once(self):
        self.dine('m1', 'Twin', 'twin')
        self.dine('m2', 'Later')
        self.assertEqual(self.names(), ['Later', 'Twin'])

    def test_at_most_twelve(self):
        self.dine('m1', *(f'Guest {i:02}' for i in range(RECENT_DINERS_LIMIT + 5)))
        self.assertEqual(len(self.names()), RECENT_DINERS_LIMIT)

    def test_only_the_newest_meals_count(self):
        self.dine('m-old', 'Oldest')
        with self.db() as db, db:  # a hundred newer ones, without a slow bootstrap for each
            account = db.execute("SELECT id FROM accounts WHERE email='alice@example.com'").fetchone()[0]
            for i in range(100):
                db.execute("INSERT INTO meals SELECT ?, state FROM meals WHERE id='m-old'", (f'n{i}',))
                db.execute("INSERT INTO participants VALUES (?,'O','Olivia',1,1)", (f'n{i}',))
                db.execute("INSERT INTO participants VALUES (?,'D1','Newer',0,1)", (f'n{i}',))
                db.execute("INSERT INTO account_meal_memberships VALUES (?,?,'O',?,'creator',0)",
                           (account, f'n{i}', self.now + i))
            db.execute("UPDATE account_meal_memberships SET associated_at=9e11 WHERE meal_id='m-old'")  # saved late
        self.assertEqual(self.names(), ['Newer'])

    def test_every_suggestion_passes_the_create_form_check(self):
        names = ('Tan, Wei', 'x' * 40, 'y' * 41, 'z' * 80, 'Zero\u200bWidth', '👨\u200d👩\u200d👧', '<b>Bob</b>', '🍜')
        self.dine('m1', *names)
        suggested = self.names()
        self.assertEqual(sorted(suggested), sorted(('Tan, Wei', 'x' * 40, '<b>Bob</b>', '🍜')))
        _, _, accepted = public_gate(lambda: 0.0).validate_inputs('Dinner', 'Me', suggested)
        self.assertEqual(accepted, suggested)

    def test_dead_sessions_and_other_credentials(self):
        creds = self.dine('m1', 'Bob')
        for credential in (AccountCredential('x' * 43), AccountCredential('short'), creds['O'], None):
            self.assertCode('invalid_session', self.authority.list_recent_diners, credential)
            self.assertCode('invalid_session', self.authority.set_diner_hidden, credential, 'Bob', True)
        self.now += 2592000 + 1
        self.assertCode('invalid_session', self.names)
        self.assertCode('invalid_session', self.authority.set_diner_hidden, self.alice, 'Bob', True)
        self.assertEqual(self.rows('SELECT * FROM account_hidden_diners'), [])

    def test_reading_never_writes(self):
        self.dine('m1', 'Bob')
        self.authority.set_diner_hidden(self.alice, 'Bob', True)
        with self.db() as db:
            before = '\n'.join(db.iterdump())
        self.names()
        with self.db() as db:
            self.assertEqual('\n'.join(db.iterdump()), before)


class HidingTests(RecentDinersAuthorityCase):
    def test_hide_and_bring_back(self):
        self.dine('m1', 'Bob', 'Cara')
        after = self.authority.set_diner_hidden(self.alice, ' BOB ', True)
        self.assertEqual((after.names, after.hidden), (('Cara',), ('Bob',)))
        self.assertEqual((self.names(), self.hidden()), (['Cara'], ['Bob']))
        self.dine('m2', 'bob')  # still hidden in a later meal, under its newest spelling
        self.assertEqual((self.names(), self.hidden()), (['Cara'], ['bob']))
        after = self.authority.set_diner_hidden(self.alice, 'Bob', False)
        self.assertEqual((after.names, after.hidden), (('bob', 'Cara'), ()))

    def test_repeats_change_nothing(self):
        self.dine('m1', 'Bob')
        for hidden, count in ((False, 0), (True, 1), (True, 1), (False, 0), (False, 0)):
            self.authority.set_diner_hidden(self.alice, 'Bob', hidden)
            self.assertEqual(len(self.rows('SELECT * FROM account_hidden_diners')), count)

    def test_hiding_makes_room_for_the_next_name(self):
        self.dine('m1', *(f'Guest {i:02}' for i in range(RECENT_DINERS_LIMIT + 1)))
        shown = self.names()
        after = self.authority.set_diner_hidden(self.alice, shown[0], True)
        self.assertEqual(len(after.names), RECENT_DINERS_LIMIT)
        self.assertNotIn(shown[0], after.names)

    def test_one_account_never_affects_another(self):
        m1 = self.dine('m1', 'Bob', 'Cara')
        self.save(self.bob, m1, 'm1', 'D1')
        self.authority.set_diner_hidden(self.alice, 'Cara', True)
        self.assertEqual((sorted(self.names(self.bob)), self.hidden(self.bob)), (['Cara', 'Olivia'], []))
        self.authority.set_diner_hidden(self.bob, 'Cara', True)
        first, second = self.rows('SELECT name_digest FROM account_hidden_diners')
        self.assertNotEqual(first, second)  # the same name leaves no common mark
        self.authority.set_diner_hidden(self.bob, 'Cara', False)
        self.assertEqual(self.hidden(), ['Cara'])

    def test_the_name_itself_is_not_stored(self):
        self.dine('m1', 'Zqname')
        self.authority.set_diner_hidden(self.alice, 'Zqname', True)
        [row] = self.rows('SELECT * FROM account_hidden_diners')
        self.assertNotIn('zqname', repr(row).lower())
        self.assertEqual(len(row[1]), 32)

    def test_a_name_from_no_meal_is_not_stored_and_reveals_nothing(self):
        self.dine('m1', 'Bob')
        self.dine('m2', 'Dev', account=self.bob)
        for name in ('Stranger', 'Dev'):
            after = self.authority.set_diner_hidden(self.alice, name, True)
            self.assertEqual((after.names, after.hidden), (('Bob',), ()))
        self.assertEqual(self.rows('SELECT * FROM account_hidden_diners'), [])

    def test_the_oldest_goes_when_the_table_is_full(self):
        others = [f'Other {i}' for i in range(HIDDEN_DINERS_LIMIT - 1)]
        for start in range(0, len(others), 90):
            self.dine(f'o{start}', *others[start:start + 90])
        self.save(self.bob, self.dine('m1', 'First', 'Second', 'Last', 'Bob'), 'm1', 'D4')
        for name in ['First', 'Second'] + others:
            self.now += 1
            self.authority.set_diner_hidden(self.alice, name, True)
        self.authority.set_diner_hidden(self.bob, 'First', True)
        self.assertEqual(self.names(), ['First', 'Last', 'Bob'])
        self.assertIn('Second', self.hidden())
        self.now -= 5000  # a clock set back must not drop the newest choice instead
        self.authority.set_diner_hidden(self.alice, 'Last', True)
        self.assertEqual(self.names(), ['First', 'Second', 'Bob'])
        self.assertEqual(self.rows('SELECT COUNT(*) FROM account_hidden_diners GROUP BY account_id ORDER BY 1'),
                         [(1,), (HIDDEN_DINERS_LIMIT,)])

    def test_unusable_names_are_refused(self):
        for name in ('', '   ', 'x' * 81, 'a\nb', '\u200b', None, 5):
            self.assertCode('invalid_input', self.authority.set_diner_hidden, self.alice, name, True)
        self.assertCode('invalid_input', self.authority.set_diner_hidden, self.alice, 'Bob', 1)

    def test_a_failure_before_the_commit_changes_nothing(self):
        self.dine('m1', 'Bob')

        def fail(stage):
            if stage == 'before_commit':
                raise RuntimeError('lost')

        self.authority._failure_hook = fail
        self.assertCode('storage_error', self.authority.set_diner_hidden, self.alice, 'Bob', True)
        self.authority._failure_hook = None
        self.assertEqual((self.names(), self.hidden()), (['Bob'], []))


class RecentDinersRouteTests(AccountRouteCase):
    GET = '/api/recent-diners'
    HIDE = '/api/recent-diners/hide'
    UNHIDE = '/api/recent-diners/unhide'

    def signed_in(self, email='alice@example.com', name='Alice'):
        browser = self.browser()
        self.assertEqual(browser.register(email=email, name=name).status, 201)
        return browser

    def every_route(self, browser, **kw):
        return [browser.get(self.GET, **kw), browser.post(self.HIDE, {'name': 'Diner D1'}, **kw),
                browser.post(self.UNHIDE, {'name': 'Diner D1'}, **kw)]

    def stored(self):
        with closing(sqlite3.connect(self.db_path)) as db:
            return db.execute('SELECT COUNT(*) FROM account_hidden_diners').fetchone()[0]

    def test_accounts_off(self):
        browser = self.browser(self.make_app(account_config=None))
        for cookies in (None, {accounts.ACCOUNT_COOKIE: 'x' * 43}):
            for response in self.every_route(browser, cookies=cookies):
                self.assertEqual((response.status, response.error), (404, 'not_found'))
                self.assertNotIn(accounts.ACCOUNT_COOKIE, response.set_cookies)

    def test_signed_out_or_a_dead_session(self):
        for response in self.every_route(self.browser()):
            self.assertEqual((response.status, response.error), (401, 'invalid_session'))
        for junk in ('x' * 43, 'short', '%00'):
            for response in self.every_route(self.browser(), cookies={accounts.ACCOUNT_COOKIE: junk}):
                self.assertEqual((response.status, response.error), (401, 'invalid_session'))
                self.assertIn('Max-Age=0', response.set_cookies[accounts.ACCOUNT_COOKIE])

    def test_sign_out_and_suspension_end_access(self):
        alice = self.signed_in()
        self.bootstrap(alice)
        token = {accounts.ACCOUNT_COOKIE: alice.account}
        alice.post('/api/auth/logout', {})
        self.assertEqual([r.status for r in self.every_route(self.browser(), cookies=token)], [401] * 3)
        alice.login()
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("UPDATE accounts SET status='suspended'")
        token = {accounts.ACCOUNT_COOKIE: alice.account}
        self.assertEqual([r.status for r in self.every_route(self.browser(), cookies=token)], [401] * 3)
        self.assertEqual(self.stored(), 0)

    def test_bearer_requests_are_refused(self):
        alice = self.signed_in()
        guest = self.bootstrap(alice).json['sessions'][0]['credential']
        for token in (guest, 'y' * 43):
            for response in self.every_route(alice, headers={'HTTP_AUTHORIZATION': 'Bearer ' + token,
                                                             'HTTP_ORIGIN': 'http://localhost:8000'}):
                self.assertEqual((response.status, response.error), (401, 'invalid_session'))
        self.assertEqual(self.stored(), 0)

    def test_names_only_and_not_cached(self):
        alice = self.signed_in()
        self.bootstrap(alice, 'zq-meal')
        for response in self.every_route(alice):
            self.assertEqual(response.status, 200, response.json)
            self.assertEqual(response.headers['Cache-Control'], 'no-store')
            self.assertEqual(set(response.json), {'ok', 'names', 'hidden'})
            self.assertEqual(sorted(response.json['names'] + response.json['hidden']), ['Diner D1', 'Diner D2'])
            self.assertEqual(response.set_cookies, {})

    def test_hide_follows_the_person_to_another_device(self):
        alice = self.signed_in()
        self.bootstrap(alice)
        self.assertEqual(alice.post(self.HIDE, {'name': 'Diner D1'}).json,
                         {'ok': True, 'names': ['Diner D2'], 'hidden': ['Diner D1']})
        phone = self.browser()
        phone.login()
        self.assertEqual(phone.get(self.GET).json['hidden'], ['Diner D1'])
        self.assertEqual(phone.post(self.UNHIDE, {'name': 'Diner D1'}).json['hidden'], [])
        self.assertEqual(alice.get(self.GET).json['hidden'], [])

    def test_accounts_are_isolated(self):
        alice = self.signed_in()
        self.bootstrap(alice)
        bob = self.signed_in('bob@example.com', 'Bob')
        for query in ('', '?account=alice@example.com', '?meal_id=m1', '?name=Diner'):
            self.assertEqual(bob.get(self.GET + query).json, {'ok': True, 'names': [], 'hidden': []})
        self.assertEqual(bob.post(self.HIDE, {'name': 'Diner D1'}).json, {'ok': True, 'names': [], 'hidden': []})
        self.assertEqual(sorted(alice.get(self.GET).json['names']), ['Diner D1', 'Diner D2'])
        self.assertEqual(alice.get(self.GET, cookies={'settletable_session': 'z' * 43}).status, 200)

    def test_changes_are_safe_from_other_sites(self):
        alice = self.signed_in()
        self.bootstrap(alice)
        for path in (self.HIDE, self.UNHIDE):
            body = {'name': 'Diner D1'}
            for origin in ('https://evil.example', 'null'):
                self.assertEqual(alice.post(path, body, headers={'HTTP_ORIGIN': origin}).error, 'origin_mismatch')
            self.assertEqual(alice.post(path, body, headers={'HTTP_REFERER': 'https://evil.example/x'}).error,
                             'origin_mismatch')
            self.assertEqual(alice.post(path, body, headers={'HTTP_X_SETTLETABLE_ACTION': ''}).error,
                             'missing_action_header')
            self.assertEqual(alice.get(path).status, 404)
        self.assertEqual(alice.request('DELETE', self.GET).status, 404)
        self.assertEqual(alice.post(self.GET, {}).status, 404)
        self.assertEqual(self.stored(), 0)

    def test_bad_bodies_are_400_and_keep_the_session(self):
        alice = self.signed_in()
        for body in ({}, {'name': 5}, {'name': None}, {'name': ''}, {'name': '  '}, {'name': 'x' * 81},
                     {'name': 'a\u0000b'}, {'name': 'Bob', 'account_id': 'x'}, ['Bob']):
            response = alice.post(self.HIDE, body)
            self.assertEqual((response.status, response.error), (400, 'invalid_input'), body)
            self.assertEqual(response.set_cookies, {})
        self.assertEqual(alice.get(self.GET).status, 200)

    def test_guest_seat_counts_only_once_saved(self):
        organizer = self.browser()
        self.bootstrap(organizer)
        bob = self.browser()
        self.redeem(bob, self.invite(organizer, 'D1'))
        bob.register(email='bob@example.com', name='Bob')
        guest = bob.guest
        self.assertEqual(bob.get(self.GET).json['names'], [])
        self.assertEqual(bob.guest, guest)
        bob.post('/api/meals/m1/associate-account', {})
        self.assertEqual(sorted(bob.get(self.GET).json['names']), ['Diner D2', 'Olivia'])

    def test_a_created_meal_feeds_the_next_form(self):
        browser = self.browser(self.make_app(public_gate=public_gate(self.clock)))
        browser.post('/api/auth/register', {'email': 'a@example.com', 'password': PASSWORD, 'display_name': 'A'})
        created = browser.post('/api/meals/public-create', {
            'meal_title': 'Dinner', 'organizer_name': 'A', 'diners': ['Tan, Wei', 'Bob'], 'turnstile_token': None,
            'idempotency_key': 'idemp-recent-diners-1', 'custom_meal_id': None})
        self.assertEqual(created.status, 201, created.json)
        self.assertEqual(sorted(browser.get(self.GET).json['names']), ['Bob', 'Tan, Wei'])
