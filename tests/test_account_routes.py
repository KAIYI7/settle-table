"""Functional tests for the account HTTP routes (SPEC account-auth-routes)."""
import os
from unittest import mock
from urllib.parse import parse_qs, urlparse

from settletable import accounts
from account_route_support import (
    CLIENT_ID, CLIENT_SECRET, ORIGIN, PASSWORD, REDIRECT_URI, AccountRouteCase, public_gate,
)


class DisabledModeTests(AccountRouteCase):
    """SPEC §2: with accounts off nothing changes and the account cookie is never read."""

    def test_auth_routes_are_not_found(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop('SETTLETABLE_ACCOUNTS_ENABLED', None)
            app = self.make_app(account_config=None)
        self.assertIsNone(app.account_config)
        b = self.browser(app)
        for method, path in (('GET', '/api/auth/session'), ('POST', '/api/auth/register'),
                             ('POST', '/api/auth/login'), ('POST', '/api/auth/logout'),
                             ('GET', '/api/auth/google/start'), ('GET', accounts.CALLBACK_PATH),
                             ('POST', '/api/meals/m1/associate-account')):
            response = b.request(method, path, {} if method == 'POST' else None)
            self.assertEqual(response.status, 404, path)
        config = b.get('/api/public-config').json
        self.assertNotIn('accounts_enabled', config)
        self.assertNotIn('google_signin_enabled', config)

    def test_account_cookie_ignored_on_meal_routes(self):
        # Issue a real account token with accounts on, then serve the same DB with accounts off.
        enabled = self.browser()
        enabled.register()
        token = enabled.account
        os.environ.pop('SETTLETABLE_ACCOUNTS_ENABLED', None)
        app = self.make_app(account_config=None)
        organizer = self.browser(app)
        self.bootstrap(organizer)
        diner = self.browser(app)
        self.redeem(diner, self.invite(organizer, 'D1'))
        plain = self.snapshot(diner)
        with_cookie = self.snapshot(diner, cookies={accounts.ACCOUNT_COOKIE: token})
        self.assertEqual(plain.status, 200)
        self.assertEqual(plain.body, with_cookie.body)
        # Without a guest cookie, an account cookie alone authorizes nothing.
        alone = self.snapshot(self.browser(app), cookies={accounts.ACCOUNT_COOKIE: token})
        self.assertEqual(alone.status, 401)


class ConfigTests(AccountRouteCase):
    def env(self, **values):
        return {f'SETTLETABLE_{k}': v for k, v in values.items()}

    def test_from_env(self):
        self.assertIsNone(accounts.AccountConfig.from_env(ORIGIN, {}))
        self.assertIsNone(accounts.AccountConfig.from_env(ORIGIN, self.env(ACCOUNTS_ENABLED='0')))
        self.assertIsNone(accounts.AccountConfig.from_env(ORIGIN, self.env(ACCOUNTS_ENABLED='')))
        # Google settings are ignored while accounts are off (no startup failure).
        self.assertIsNone(accounts.AccountConfig.from_env(ORIGIN, self.env(
            ACCOUNTS_ENABLED='0', GOOGLE_CLIENT_ID='junk')))
        self.assertEqual(accounts.AccountConfig.from_env(ORIGIN, self.env(ACCOUNTS_ENABLED='1')),
                         accounts.AccountConfig())
        cfg = accounts.AccountConfig.from_env(ORIGIN, self.env(
            ACCOUNTS_ENABLED='1', GOOGLE_CLIENT_ID=CLIENT_ID, GOOGLE_CLIENT_SECRET=CLIENT_SECRET))
        self.assertEqual(cfg.google.redirect_uri, REDIRECT_URI)
        self.assertNotIn(CLIENT_SECRET, repr(cfg))
        for bad in (dict(ACCOUNTS_ENABLED='true'), dict(ACCOUNTS_ENABLED='yes'),
                    dict(ACCOUNTS_ENABLED='1', GOOGLE_CLIENT_ID=CLIENT_ID),
                    dict(ACCOUNTS_ENABLED='1', GOOGLE_CLIENT_SECRET=CLIENT_SECRET),
                    dict(ACCOUNTS_ENABLED='1', GOOGLE_CLIENT_ID='not-a-client', GOOGLE_CLIENT_SECRET=CLIENT_SECRET),
                    dict(ACCOUNTS_ENABLED='1', GOOGLE_CLIENT_ID=CLIENT_ID, GOOGLE_CLIENT_SECRET='has space')):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                accounts.AccountConfig.from_env(ORIGIN, self.env(**bad))

    def test_redirect_uri_rules(self):
        ok = ('https://settle.kybuilds.com/api/auth/google/callback',
              'http://localhost:8765/api/auth/google/callback',
              'http://127.0.0.1:8765/api/auth/google/callback')
        bad = ('http://settle.kybuilds.com/api/auth/google/callback',
               'https://settle.kybuilds.com/api/auth/google/callback/',
               'https://settle.kybuilds.com/other',
               'https://settle.kybuilds.com/api/auth/google/callback?x=1',
               'https://user:pw@settle.kybuilds.com/api/auth/google/callback',
               'ftp://settle.kybuilds.com/api/auth/google/callback')
        for uri in ok:
            self.assertEqual(accounts.google_config(CLIENT_ID, CLIENT_SECRET, uri).redirect_uri, uri)
        for uri in bad:
            with self.subTest(uri=uri), self.assertRaises(ValueError):
                accounts.google_config(CLIENT_ID, CLIENT_SECRET, uri)

    def test_public_config_flags(self):
        config = self.browser().get('/api/public-config').json
        self.assertIs(config['accounts_enabled'], True)
        self.assertIs(config['google_signin_enabled'], True)


class PasswordRouteTests(AccountRouteCase):
    def test_register_sets_strict_host_only_cookie_and_hides_token(self):
        b = self.browser()
        response = b.register()
        self.assertEqual(response.status, 201)
        cookie = response.set_cookies[accounts.ACCOUNT_COOKIE]
        self.assertTrue(cookie.startswith('__Host-settletable_account='))
        self.assertNotIn('Domain', cookie)
        for attribute in ('HttpOnly', 'Secure', 'SameSite=Strict', 'Path=/;', 'Max-Age=2592000'):
            self.assertIn(attribute, cookie)
        self.assertEqual(response.json['account'], {
            'display_name': 'Alice', 'email': 'alice@example.com', 'email_verified': False,
            'providers': ['password']})
        self.assertTrue(response.json['created'])
        self.assertNotIn(b.account.encode(), response.body)
        session = b.get('/api/auth/session')
        self.assertTrue(session.json['signed_in'])
        self.assertEqual(session.json['account']['email'], 'alice@example.com')
        self.assertIs(session.json['google_enabled'], True)

    def test_register_errors(self):
        b = self.browser()
        b.register()
        cases = (
            ({'email': 'alice@example.com', 'password': PASSWORD, 'display_name': 'A'}, 409, 'account_exists'),
            ({'email': 'bob@example.com', 'password': 'short', 'display_name': 'B'}, 400, 'weak_password'),
            ({'email': 'not-an-email', 'password': PASSWORD, 'display_name': 'B'}, 400, 'invalid_email'),
            ({'email': 'bob@example.com', 'password': PASSWORD}, 400, 'invalid_input'),
            ({'email': 'bob@example.com', 'password': PASSWORD, 'display_name': 'B', 'x': 1}, 400, 'invalid_input'),
            ({'email': 'bob@example.com', 'password': 123, 'display_name': 'B'}, 400, 'invalid_input'),
        )
        for i, (body, status, error) in enumerate(cases):
            with self.subTest(body=body):
                response = self.browser(remote_addr=f'10.0.0.{i + 10}').post('/api/auth/register', body)
                self.assertEqual((response.status, response.error), (status, error))

    def test_login_logout_and_fresh_token(self):
        self.browser().register()
        b = self.browser()
        self.assertEqual(b.login(password='wrong password here').status, 401)
        self.assertEqual(b.login(password='wrong password here').error, 'invalid_credentials')
        self.assertEqual(b.login().status, 200)
        first = b.account
        response = b.login()
        self.assertEqual(response.status, 200)
        self.assertNotEqual(b.account, first)
        self.assertFalse(response.json['created'])
        # The token presented at sign-in is revoked (no session fixation).
        stale = self.browser().get('/api/auth/session', cookies={accounts.ACCOUNT_COOKIE: first})
        self.assertFalse(stale.json['signed_in'])
        self.assertIn('Max-Age=0', stale.set_cookies[accounts.ACCOUNT_COOKIE])
        current = b.account
        out = b.post('/api/auth/logout')
        self.assertEqual(out.status, 200)
        self.assertIn('Max-Age=0', out.set_cookies[accounts.ACCOUNT_COOKIE])
        self.assertIsNone(b.account)
        replay = self.browser().get('/api/auth/session', cookies={accounts.ACCOUNT_COOKIE: current})
        self.assertFalse(replay.json['signed_in'])
        # Logging out with no session still succeeds and clears the cookie.
        self.assertEqual(self.browser().post('/api/auth/logout').status, 200)

    def test_logout_everywhere_and_password_change(self):
        phone = self.browser()
        phone.register()
        laptop = self.browser()
        laptop.login()
        self.assertEqual(self.browser().post('/api/auth/password', {
            'current_password': PASSWORD, 'new_password': 'a brand new passphrase'}).error, 'invalid_session')
        wrong = laptop.post('/api/auth/password', {'current_password': 'not my password!',
                                                  'new_password': 'another fine passphrase'})
        self.assertEqual((wrong.status, wrong.error), (401, 'invalid_credentials'))
        changed = laptop.post('/api/auth/password', {'current_password': PASSWORD,
                                                    'new_password': 'a brand new passphrase'})
        self.assertEqual(changed.status, 200)
        self.assertFalse(phone.get('/api/auth/session').json['signed_in'])
        self.assertTrue(laptop.get('/api/auth/session').json['signed_in'])
        self.assertEqual(self.browser().login(password='a brand new passphrase').status, 200)
        everywhere = laptop.post('/api/auth/logout-all')
        self.assertEqual(everywhere.status, 200)
        self.assertGreaterEqual(everywhere.json['revoked'], 2)
        self.assertEqual(laptop.post('/api/auth/logout-all').error, 'invalid_session')

    def test_csrf_rules_apply(self):
        b = self.browser()
        no_header = b.post('/api/auth/register', {'email': 'c@example.com', 'password': PASSWORD,
                                                  'display_name': 'C'}, headers={'HTTP_X_SETTLETABLE_ACTION': ''})
        self.assertEqual(no_header.error, 'missing_action_header')
        foreign = b.post('/api/auth/login', {'email': 'c@example.com', 'password': PASSWORD},
                         headers={'HTTP_ORIGIN': 'https://evil.example'})
        self.assertEqual((foreign.status, foreign.error), (403, 'origin_mismatch'))
        no_origin = b.post('/api/auth/logout', headers={'HTTP_REFERER': ''})
        self.assertEqual(no_origin.error, 'origin_mismatch')

    def test_per_ip_limits(self):
        for i in range(5):
            self.assertEqual(self.browser(remote_addr='10.1.1.1').register(email=f'u{i}@example.com').status, 201)
        limited = self.browser(remote_addr='10.1.1.1').register(email='u9@example.com')
        self.assertEqual((limited.status, limited.error), (429, 'rate_limit_exceeded'))
        self.assertTrue(int(limited.headers['Retry-After']) > 0)
        self.assertEqual(self.browser(remote_addr='10.1.1.2').register(email='u9@example.com').status, 201)
        self.clock.now += 3601
        self.assertEqual(self.browser(remote_addr='10.1.1.1').register(email='u10@example.com').status, 201)

    def test_per_email_lock_maps_to_429(self):
        self.browser().register()
        b = self.browser(remote_addr='10.2.2.2')
        for _ in range(10):
            b.login(password='wrong password here')
        locked = b.login()
        self.assertEqual((locked.status, locked.error), (429, 'login_throttled'))


class ResolutionTests(AccountRouteCase):
    """SPEC §6 / roadmap §8.3 matrix."""

    def setUp(self):
        super().setUp()
        # Each browser holds an account seat plus an agreeing guest cookie for the same seat.
        self.organizer = self.browser()
        self.bootstrap(self.organizer)
        self.organizer.register(email='olivia@example.com', name='Olivia')
        self.link_keeping_guest(self.organizer)
        self.diner = self.browser()
        self.redeem(self.diner, self.invite(self.organizer, 'D1'))
        self.diner.register(email='dan@example.com', name='Dan')
        self.link_keeping_guest(self.diner)

    def acts_as(self, browser, **kw):
        response = self.snapshot(browser, **kw)
        return response.status, (response.json or {}).get('current_participant_id') or response.error

    def test_signed_in_bootstrap_and_redeem_bind_seats(self):
        self.assertEqual(self.acts_as(self.organizer, cookies={'settletable_session': None}), (200, 'O'))
        self.assertEqual(self.acts_as(self.diner, cookies={'settletable_session': None}), (200, 'D1'))
        # The organizer can act through the account alone.
        token = self.organizer.post('/api/meals/m1/invitations', {'participant_id': 'D2', 'invite_ttl': 600},
                                    cookies={'settletable_session': None})
        self.assertEqual(token.status, 201)

    def test_agreeing_cookies_act_as_account(self):
        self.assertEqual(self.acts_as(self.diner), (200, 'D1'))

    def test_conflicting_seats_are_rejected(self):
        status, error = self.acts_as(self.diner, cookies={'settletable_session': self.organizer.guest})
        self.assertEqual((status, error), (409, 'conflicting_credentials'))
        apply = self.diner.post('/api/meals/m1/apply', {'kind': 'Finalize'},
                                cookies={'settletable_session': self.organizer.guest})
        self.assertEqual((apply.status, apply.error), (409, 'conflicting_credentials'))
        # Routes that never resolve still work, so the user can get out of the conflict.
        self.assertEqual(self.diner.post('/api/meals/m1/session/exit',
                                         cookies={'settletable_session': self.organizer.guest}).status, 200)

    def test_account_without_membership_falls_back_to_guest(self):
        stranger = self.browser()
        stranger.register(email='sam@example.com', name='Sam')
        self.assertEqual(self.acts_as(stranger, cookies={'settletable_session': self.diner.guest}), (200, 'D1'))
        self.assertEqual(self.acts_as(stranger)[0], 401)

    def test_invalid_account_cookie_falls_back_to_guest(self):
        for value in ('garbage', 'A' * 43, ''):
            with self.subTest(value=value):
                self.assertEqual(self.acts_as(self.diner, cookies={accounts.ACCOUNT_COOKIE: value}), (200, 'D1'))
        token = self.diner.account
        self.diner.post('/api/auth/logout')
        self.assertEqual(self.acts_as(self.diner), (200, 'D1'))
        self.assertEqual(self.acts_as(self.browser(), cookies={accounts.ACCOUNT_COOKIE: token})[0], 401)

    def test_neither_valid_is_401(self):
        self.assertEqual(self.acts_as(self.browser(), cookies={accounts.ACCOUNT_COOKIE: 'x' * 43,
                                                             'settletable_session': 'y' * 43})[0], 401)

    def test_bearer_requests_ignore_the_account_cookie(self):
        # Bearer D1 with the organizer's account cookie: guest-only semantics, no 409.
        response = self.snapshot(self.browser(), cookies={accounts.ACCOUNT_COOKIE: self.organizer.account},
                                 headers={'HTTP_AUTHORIZATION': f'Bearer {self.diner.guest}'})
        self.assertEqual((response.status, response.json['current_participant_id']), (200, 'D1'))

    def test_rotate_stays_guest_only(self):
        rotate = self.diner.post('/api/meals/m1/session/rotate', cookies={'settletable_session': None})
        self.assertEqual(rotate.status, 401)
        self.assertEqual(self.diner.post('/api/meals/m1/session/rotate').status, 200)


class LinkingTests(AccountRouteCase):
    def setUp(self):
        super().setUp()
        self.organizer = self.browser()
        self.bootstrap(self.organizer)

    def test_explicit_associate_binds_and_clears_guest_cookie(self):
        diner = self.browser()
        self.redeem(diner, self.invite(self.organizer, 'D1'))
        diner.register(email='dan@example.com', name='Dan')
        response = diner.post('/api/meals/m1/associate-account')
        self.assertEqual(response.status, 200)
        self.assertEqual(response.json, {'ok': True, 'meal_id': 'm1', 'participant_id': 'D1', 'is_organizer': False})
        self.assertIn('Max-Age=0', response.set_cookies['settletable_session'])
        self.assertIsNone(diner.guest)
        self.assertEqual(self.snapshot(diner).json['current_participant_id'], 'D1')
        # Idempotent with a fresh guest session for the same seat is not needed; a second call
        # without the guest cookie is refused.
        self.assertEqual(diner.post('/api/meals/m1/associate-account').error, 'invalid_session')

    def test_organizer_can_bind_own_seat(self):
        self.organizer.register(email='olivia@example.com', name='Olivia')
        response = self.organizer.post('/api/meals/m1/associate-account')
        self.assertEqual(response.json['is_organizer'], True)

    def test_redeem_while_signed_in_links_seat(self):
        diner = self.browser()
        diner.register(email='dan@example.com', name='Dan')
        response = self.redeem(diner, self.invite(self.organizer, 'D1'))
        self.assertEqual(response.status, 200)
        self.assertIs(response.json['account_linked'], True)
        self.assertEqual(self.snapshot(diner, cookies={'settletable_session': None}).json['current_participant_id'],
                         'D1')

    def test_guest_responses_are_unchanged(self):
        diner = self.browser()
        response = self.redeem(diner, self.invite(self.organizer, 'D1'))
        self.assertEqual(set(response.json), {'ok', 'meal_id', 'participant_id'})

    def test_failed_link_keeps_the_redemption(self):
        diner = self.browser()
        diner.register(email='dan@example.com', name='Dan')
        self.redeem(diner, self.invite(self.organizer, 'D1'))
        # The same account opens a second seat's invitation: one seat per account per meal.
        response = self.redeem(diner, self.invite(self.organizer, 'D2'))
        self.assertEqual(response.status, 200)
        self.assertEqual((response.json['account_linked'], response.json['account_link_error']),
                         (False, 'membership_conflict'))
        self.assertIsNotNone(diner.guest)
        self.assertEqual(self.snapshot(diner).status, 409)
        self.assertEqual(self.snapshot(diner, cookies={accounts.ACCOUNT_COOKIE: None}).json['current_participant_id'],
                         'D2')

    def test_join_request_claim_links_seat(self):
        joiner = self.browser()
        joiner.register(email='jo@example.com', name='Jo')
        created = joiner.post('/api/meals/m1/join-requests', {'display_name': 'Diner D2'})
        self.assertEqual(created.status, 201, created.json)
        request_id, claim_token = created.json['request_id'], created.json['claim_token']
        reviewed = self.organizer.post(f'/api/meals/m1/join-requests/{request_id}/review', {'action': 'approve'})
        self.assertEqual(reviewed.status, 200, reviewed.json)
        claimed = joiner.post(f'/api/meals/m1/join-requests/{request_id}/claim', {'claim_token': claim_token})
        self.assertEqual(claimed.status, 200, claimed.json)
        self.assertIs(claimed.json['account_linked'], True)
        snap = self.snapshot(joiner, cookies={'settletable_session': None})
        self.assertEqual(snap.json['current_participant_id'], claimed.json['participant_id'])

    def test_organizer_recovery_rebinds_signed_in_claimer(self):
        self.organizer.register(email='olivia@example.com', name='Olivia')
        self.organizer.post('/api/meals/m1/associate-account')
        issued = self.organizer.post('/api/meals/m1/organizer-claims', {'claim_ttl': 600})
        self.assertEqual(issued.status, 201, issued.json)
        new_device = self.browser()
        new_device.login(email='olivia@example.com')
        claimed = new_device.post('/api/meals/m1/organizer-claims/claim', {'claim_token': issued.json['token']})
        self.assertEqual(claimed.status, 200, claimed.json)
        self.assertIs(claimed.json['account_linked'], True)
        self.assertEqual(self.snapshot(new_device, cookies={'settletable_session': None})
                         .json['current_participant_id'], 'O')

    def test_signed_in_bootstrap_with_invalid_account_cookie_creates_guest_meal(self):
        b = self.browser()
        response = b.post('/api/meals/m2/bootstrap', {'participants': [{'id': 'O', 'name': 'O', 'organizer': True}]},
                          cookies={accounts.ACCOUNT_COOKIE: 'z' * 43})
        self.assertEqual(response.status, 201)
        self.assertIs(response.json['account_linked'], False)
        plain = self.browser().post('/api/meals/m3/bootstrap',
                                    {'participants': [{'id': 'O', 'name': 'O', 'organizer': True}]})
        self.assertNotIn('account_linked', plain.json)

    def test_signed_in_public_creation_binds_organizer(self):
        app = self.make_app(public_gate=public_gate(self.clock))
        b = self.browser(app)
        b.register(email='pub@example.com', name='Pub')
        response = b.post('/api/meals/public-create', {'meal_title': 'Team lunch', 'organizer_name': 'Pub',
                                                       'diners': ['Ann']})
        self.assertEqual(response.status, 201, response.json)
        self.assertIs(response.json['account_linked'], True)
        meal_id = response.json['meal_id']
        snap = self.snapshot(b, meal_id=meal_id, cookies={'settletable_session': None})
        self.assertEqual((snap.status, snap.json['is_organizer']), (200, True))



class SignOutEndsLinkedSeatsTests(AccountRouteCase):
    """Review M1 (account-login-ui): a seat linked to the account leaves no guest cookie behind,
    so signing out of the account ends access on a shared browser."""

    def setUp(self):
        super().setUp()
        self.organizer = self.browser()
        self.bootstrap(self.organizer)

    def assert_cleared_and_signout_ends_access(self, browser, response, meal_id='m1'):
        self.assertIs(response.json['account_linked'], True)
        self.assertIn('Max-Age=0', response.set_cookies['settletable_session'])
        self.assertIsNone(browser.guest)
        self.assertEqual(self.snapshot(browser, meal_id=meal_id).status, 200)
        self.assertEqual(browser.post('/api/auth/logout').status, 200)
        self.assertEqual(self.snapshot(browser, meal_id=meal_id).status, 401)

    def test_signed_in_redeem(self):
        diner = self.browser()
        diner.register(email='dan@example.com', name='Dan')
        self.assert_cleared_and_signout_ends_access(diner, self.redeem(diner, self.invite(self.organizer, 'D1')))

    def test_signed_in_join_request_claim(self):
        joiner = self.browser()
        joiner.register(email='jo@example.com', name='Jo')
        created = joiner.post('/api/meals/m1/join-requests', {'display_name': 'Diner D2'})
        request_id, claim_token = created.json['request_id'], created.json['claim_token']
        self.organizer.post(f'/api/meals/m1/join-requests/{request_id}/review', {'action': 'approve'})
        claimed = joiner.post(f'/api/meals/m1/join-requests/{request_id}/claim', {'claim_token': claim_token})
        self.assertEqual(claimed.status, 200, claimed.json)
        self.assert_cleared_and_signout_ends_access(joiner, claimed)

    def test_signed_in_organizer_claim(self):
        issued = self.organizer.post('/api/meals/m1/organizer-claims', {'claim_ttl': 600})
        claimer = self.browser()
        claimer.register(email='olivia@example.com', name='Olivia')
        claimed = claimer.post('/api/meals/m1/organizer-claims/claim', {'claim_token': issued.json['token']})
        self.assertEqual(claimed.status, 200, claimed.json)
        self.assert_cleared_and_signout_ends_access(claimer, claimed)

    def test_signed_in_bootstrap(self):
        creator = self.browser()
        creator.register(email='cy@example.com', name='Cy')
        self.assert_cleared_and_signout_ends_access(creator, self.bootstrap(creator, meal_id='m2'), meal_id='m2')

    def test_signed_in_public_creation_and_replay(self):
        app = self.make_app(public_gate=public_gate(self.clock))
        b = self.browser(app)
        b.register(email='pub@example.com', name='Pub')
        body = {'meal_title': 'Team lunch', 'organizer_name': 'Pub', 'diners': ['Ann'], 'idempotency_key': 'idem-1'}
        first = b.post('/api/meals/public-create', body)
        self.assertEqual(first.status, 201, first.json)
        replay = b.post('/api/meals/public-create', body)
        self.assertEqual((replay.status, replay.json['meal_id']), (201, first.json['meal_id']))
        self.assertIn('Max-Age=0', replay.set_cookies['settletable_session'])
        # A replay from a browser whose account does not hold the seat still gets the guest cookie.
        other = self.browser(app)
        other_replay = other.post('/api/meals/public-create', body)
        self.assertEqual(other_replay.status, 201)
        self.assertIsNotNone(other.guest)
        self.assertEqual(self.snapshot(other, meal_id=first.json['meal_id']).status, 200)
        self.assert_cleared_and_signout_ends_access(b, first, meal_id=first.json['meal_id'])

    def test_guest_and_failed_link_keep_the_cookie(self):
        guest = self.browser()
        response = self.redeem(guest, self.invite(self.organizer, 'D1'))
        self.assertNotIn('account_linked', response.json)
        self.assertIsNotNone(guest.guest)
        signed_in = self.browser()
        signed_in.register(email='dan@example.com', name='Dan')
        self.redeem(signed_in, self.invite(self.organizer, 'D2'))
        # A second seat in the same meal cannot join the account, so the guest cookie stays.
        organizer3 = self.browser()
        self.bootstrap(organizer3, meal_id='m3', diners=('D1', 'D2', 'D3'))
        self.redeem(signed_in, self.invite(organizer3, 'D1', meal_id='m3'), meal_id='m3')
        failed = self.redeem(signed_in, self.invite(organizer3, 'D2', meal_id='m3'), meal_id='m3')
        self.assertIs(failed.json['account_linked'], False)
        self.assertNotIn('Max-Age=0', failed.set_cookies['settletable_session'])
        self.assertIsNotNone(signed_in.guest)

    def test_revoked_account_cookie_still_reports_account_seat_false(self):
        diner = self.browser()
        self.redeem(diner, self.invite(self.organizer, 'D1'))
        diner.register(email='dan@example.com', name='Dan')
        token = diner.account
        diner.post('/api/auth/logout')
        snap = self.snapshot(diner, cookies={accounts.ACCOUNT_COOKIE: token})
        self.assertEqual(snap.status, 200)
        self.assertIs(snap.json['account_seat'], False)


class GoogleFlowTests(AccountRouteCase):
    def test_start_redirect_and_pkce(self):
        b = self.browser()
        response = b.google_start()
        self.assertEqual(response.status, 302)
        url = urlparse(response.location)
        self.assertEqual(f'{url.scheme}://{url.netloc}{url.path}', accounts.GOOGLE_AUTH_URL)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        self.assertEqual(query['client_id'], CLIENT_ID)
        self.assertEqual(query['redirect_uri'], REDIRECT_URI)
        self.assertEqual(query['scope'], 'openid email profile')
        self.assertEqual(query['response_type'], 'code')
        self.assertEqual(query['code_challenge_method'], 'S256')
        self.assertNotIn(CLIENT_SECRET, response.location)
        cookie = response.set_cookies[accounts.OAUTH_COOKIE]
        self.assertTrue(cookie.startswith('__Host-settletable_oauth='))
        for attribute in ('HttpOnly', 'Secure', 'SameSite=Lax', 'Path=/;', 'Max-Age=600'):
            self.assertIn(attribute, cookie)
        issued, state, nonce, verifier, mac = b.jar[accounts.OAUTH_COOKIE].split('.')
        self.assertEqual(len(mac), 43)
        self.assertEqual((query['state'], query['nonce']), (state, nonce))
        self.assertEqual(query['code_challenge'], accounts.pkce_challenge(verifier))
        self.assertNotIn(verifier, response.location)

    def test_successful_sign_in_creates_then_reuses_account(self):
        b = self.browser()
        response = self.google_sign_in(b)
        self.assertEqual((response.status, response.location), (302, '/'))
        self.assertIn('Max-Age=0', response.set_cookies[accounts.OAUTH_COOKIE])
        self.assertIn('SameSite=Strict', response.set_cookies[accounts.ACCOUNT_COOKIE])
        call = self.fake_google.calls[-1]
        self.assertEqual(call['url'], accounts.GOOGLE_TOKEN_URL)
        self.assertEqual(call['form']['grant_type'], 'authorization_code')
        self.assertEqual(call['form']['client_secret'], CLIENT_SECRET)
        self.assertEqual(call['form']['redirect_uri'], REDIRECT_URI)
        self.assertEqual(call['form']['code'], '4/0AbCdEf-code')
        self.assertEqual(len(call['form']['code_verifier']), 64)
        session = b.get('/api/auth/session').json
        self.assertEqual(session['account'], {'display_name': 'Gwen Google', 'email': 'gwen@example.com',
                                              'email_verified': True, 'providers': ['google']})
        first = b.account
        again = self.browser()
        self.google_sign_in(again)
        self.assertNotEqual(again.account, first)
        self.assertEqual(again.get('/api/auth/session').json['account']['email'], 'gwen@example.com')
        rows = self.app.get_authority()._db.execute('SELECT COUNT(*) FROM accounts').fetchone()[0]
        self.assertEqual(rows, 1)

    def test_google_unavailable_when_not_configured(self):
        self.google = False
        app = self.make_app()
        b = self.browser(app)
        response = b.google_start()
        self.assertEqual(response.location, '/#/signin?error=google_unavailable')
        self.assertIs(b.get('/api/public-config').json['google_signin_enabled'], False)
        self.assertIs(b.get('/api/auth/session').json['google_enabled'], False)


class SnapshotSeatSourceTests(AccountRouteCase):
    """SPEC account-login-ui §7: the snapshot says which credential it acted through."""

    def setUp(self):
        super().setUp()
        self.organizer = self.browser()
        self.bootstrap(self.organizer)

    def test_account_seat_true_and_false(self):
        diner = self.browser()
        self.redeem(diner, self.invite(self.organizer, 'D1'))
        diner.register(email='dan@example.com', name='Dan')
        before = self.snapshot(diner).json
        self.assertIs(before['account_seat'], False)
        self.assertEqual(diner.post('/api/meals/m1/associate-account').status, 200)
        after = self.snapshot(diner).json
        self.assertIs(after['account_seat'], True)
        self.assertEqual(after['current_participant_id'], 'D1')

    def test_absent_without_account_cookie_or_for_bearer(self):
        diner = self.browser()
        self.redeem(diner, self.invite(self.organizer, 'D1'))
        self.assertNotIn('account_seat', self.snapshot(diner).json)
        signed_in = self.browser()
        signed_in.register(email='sam@example.com', name='Sam')
        bearer = self.snapshot(signed_in, headers={'HTTP_AUTHORIZATION': f'Bearer {diner.guest}'})
        self.assertEqual(bearer.status, 200)
        self.assertNotIn('account_seat', bearer.json)

    def test_absent_with_accounts_off(self):
        enabled = self.browser()
        enabled.register()
        token = enabled.account
        app = self.make_app(account_config=None)
        organizer = self.browser(app)
        self.bootstrap(organizer, meal_id='m2')
        response = self.snapshot(organizer, meal_id='m2', cookies={accounts.ACCOUNT_COOKIE: token})
        self.assertEqual(response.status, 200)
        self.assertNotIn('account_seat', response.json)
