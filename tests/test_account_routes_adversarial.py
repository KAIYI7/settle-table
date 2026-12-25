"""Adversarial tests for the account HTTP routes (SPEC account-auth-routes)."""
import json
from unittest import mock  # noqa: F401  (used by regression tests)
from urllib.parse import parse_qs, urlparse

from settletable import accounts
from settletable.transport import redact_log_string
from account_route_support import (
    CLIENT_ID, CLIENT_SECRET, AccountRouteCase, Clock, id_token,
)


class GoogleCallbackAttackTests(AccountRouteCase):
    def start(self, browser):
        query = parse_qs(urlparse(browser.google_start().location).query)
        self.fake_google.nonce = query['nonce'][0]
        return query['state'][0]

    def callback(self, browser, query):
        return browser.get(f'{accounts.CALLBACK_PATH}?{query}')

    def assert_failed(self, response, code):
        self.assertEqual(response.status, 302)
        self.assertEqual(response.location, f'/#/signin?error={code}')
        self.assertNotIn(accounts.ACCOUNT_COOKIE, response.set_cookies)
        self.assertIn('Max-Age=0', response.set_cookies[accounts.OAUTH_COOKIE])
        count = self.app.get_authority()._db.execute('SELECT COUNT(*) FROM accounts').fetchone()[0]
        self.assertEqual(count, 0)

    def test_state_must_match_this_browsers_cookie(self):
        victim, attacker = self.browser(), self.browser()
        attacker_state = self.start(attacker)
        self.start(victim)
        # Login CSRF: the attacker's state and code replayed into the victim's browser.
        self.assert_failed(self.callback(victim, f'state={attacker_state}&code=attacker-code'),
                           'google_state_mismatch')
        # No pending request at all.
        self.assert_failed(self.callback(self.browser(), f'state={attacker_state}&code=c'), 'google_state_mismatch')
        self.assertEqual(self.fake_google.calls, [])

    def test_stale_tampered_or_duplicated_state(self):
        b = self.browser()
        state = self.start(b)
        self.clock.now += accounts.OAUTH_COOKIE_TTL + 1
        self.assert_failed(self.callback(b, f'state={state}&code=c'), 'google_state_mismatch')
        self.clock.now -= accounts.OAUTH_COOKIE_TTL + 1
        for tampered in ('1.2.3', 'x' * 150, f"{int(self.clock())}.{'a' * 43}.{'b' * 43}.{'c' * 10}"):
            with self.subTest(tampered=tampered):
                self.assert_failed(self.browser().get(f'{accounts.CALLBACK_PATH}?state={"a" * 43}&code=c',
                                                      cookies={accounts.OAUTH_COOKIE: tampered}),
                                   'google_state_mismatch')
        b = self.browser()
        state = self.start(b)
        self.assert_failed(self.callback(b, f'state={state}&state={state}&code=c'), 'google_state_mismatch')
        b = self.browser()
        state = self.start(b)
        self.assert_failed(self.callback(b, f'state={state}é&code=c'), 'google_state_mismatch')
        self.assertEqual(self.fake_google.calls, [])

    def test_provider_error_is_a_fixed_code(self):
        b = self.browser()
        state = self.start(b)
        response = self.callback(b, f'state={state}&error=access_denied&error_description=<script>')
        self.assert_failed(response, 'google_cancelled')
        self.assertNotIn('script', response.location)
        # An error without a valid state reveals nothing more than a state mismatch.
        self.assert_failed(self.callback(self.browser(), 'error=access_denied'), 'google_state_mismatch')

    def test_callback_clears_pending_request(self):
        b = self.browser()
        state = self.start(b)
        self.assertEqual(self.callback(b, f'state={state}&code=c').location, '/')
        self.assertNotIn(accounts.OAUTH_COOKIE, b.jar)
        # A second callback in the same browser has no pending request left.
        self.assertEqual(self.callback(b, f'state={state}&code=c').location, '/#/signin?error=google_state_mismatch')

    def test_exchange_failures(self):
        cases = (
            dict(status=400, raw=b'{"error":"invalid_grant"}'),
            dict(status=200, raw=b'not json'),
            dict(status=200, raw=b'{"access_token":"x"}'),
            dict(status=200, raw=b'{"id_token":1}'),
            dict(status=200, raw=b'{"id_token":"a","id_token":"b"}'),
            dict(status=200, raw=b'{"id_token":"' + b'a' * 70000 + b'"}'),
            dict(raise_error=True),
        )
        for case in cases:
            with self.subTest(case={k: (v[:40] if isinstance(v, bytes) else v) for k, v in case.items()}):
                self.fake_google.status = case.get('status', 200)
                self.fake_google.raw = case.get('raw')
                self.fake_google.raise_error = case.get('raise_error', False)
                b = self.browser()
                state = self.start(b)
                self.assert_failed(self.callback(b, f'state={state}&code=c'), 'google_exchange_failed')
        b = self.browser()
        self.fake_google.raw, self.fake_google.raise_error, self.fake_google.status = None, False, 200
        state = self.start(b)
        self.assert_failed(self.callback(b, f'state={state}&code={"x" * 3000}'), 'google_exchange_failed')
        self.assert_failed(self.callback(b, f'state={state}'), 'google_state_mismatch')

    def test_every_id_token_claim_is_checked(self):
        now = int(self.clock())
        bad_claims = {
            'issuer': dict(iss='https://evil.example'),
            'audience': dict(aud='999-other.apps.googleusercontent.com', azp=...),
            'audience list without azp': dict(aud=[CLIENT_ID, 'other'], azp=...),
            'audience list wrong azp': dict(aud=[CLIENT_ID, 'other'], azp='other'),
            'azp mismatch': dict(azp='other-client'),
            'expired': dict(exp=now - 61),
            'exp missing': dict(exp=...),
            'exp as string': dict(exp=str(now + 3600)),
            'iat far future': dict(iat=now + 301),
            'nonce mismatch': dict(nonce='n' * 43),
            'nonce missing': dict(nonce=...),
            'sub missing': dict(sub=...),
            'sub not ascii': dict(sub='ü123'),
            'sub too long': dict(sub='1' * 256),
            'sub not string': dict(sub=12345),
        }
        for label, overrides in bad_claims.items():
            with self.subTest(label=label):
                b = self.browser()
                state = self.start(b)
                self.fake_google.claims = self.fake_google.good_claims(**overrides)
                self.assert_failed(self.callback(b, f'state={state}&code=c'), 'google_token_invalid')

    def test_malformed_id_tokens(self):
        tokens = ('a.b', 'a.b.c.d', 'a..c', '!!.e30.c', id_token(None, raw_payload=b'[1,2]'),
                  id_token(None, raw_payload=b'{"sub":"1","sub":"2"}'), id_token(None, raw_payload=b'\xff\xfe'))
        for token in tokens:
            with self.subTest(token=token[:30]):
                self.fake_google.raw = json.dumps({'id_token': token}).encode()
                b = self.browser()
                state = self.start(b)
                self.assert_failed(self.callback(b, f'state={state}&code=c'), 'google_token_invalid')

    def test_tolerated_clock_skew_and_audience_list(self):
        now = int(self.clock())
        for overrides in (dict(exp=now - 59), dict(iat=now + 299), dict(iss='accounts.google.com'),
                          dict(aud=[CLIENT_ID, 'other'], azp=CLIENT_ID), dict(azp=...)):
            with self.subTest(overrides=overrides):
                b = self.browser()
                self.assertEqual(self.google_sign_in(b, **overrides).location, '/')

    def test_email_verified_must_be_boolean_true(self):
        b = self.browser()
        self.google_sign_in(b, email_verified='true')
        account = b.get('/api/auth/session').json['account']
        self.assertFalse(account['email_verified'])
        self.assertIsNone(account['email'])

    def test_display_name_is_sanitized(self):
        cases = {
            'Gwen\x00‮Google\n': 'Gwen Google',
            'x' * 200: 'x' * 80,
            '   ': 'gwen',
        }
        for i, (raw, expected) in enumerate(cases.items()):
            with self.subTest(raw=raw[:20]):
                b = self.browser()
                self.google_sign_in(b, sub=f'sub-{i}', name=raw)
                self.assertEqual(b.get('/api/auth/session').json['account']['display_name'], expected)
        b = self.browser()
        self.google_sign_in(b, sub='sub-x', name=..., email=...)
        self.assertEqual(b.get('/api/auth/session').json['account']['display_name'], 'Google user')

    def test_no_linking_by_email(self):
        password_user = self.browser()
        password_user.register(email='gwen@example.com', name='Gwen')
        google_user = self.browser()
        self.google_sign_in(google_user)
        info = google_user.get('/api/auth/session').json['account']
        self.assertEqual(info['providers'], ['google'])
        # Same address, but never merged: the password email is unverified (Phase 1 I8).
        self.assertEqual(password_user.get('/api/auth/session').json['account']['providers'], ['password'])
        count = self.app.get_authority()._db.execute('SELECT COUNT(*) FROM accounts').fetchone()[0]
        self.assertEqual(count, 2)

    def test_start_rate_limit_redirects(self):
        for _ in range(20):
            self.browser(remote_addr='10.9.9.9').google_start()
        response = self.browser(remote_addr='10.9.9.9').google_start()
        self.assertEqual(response.location, '/#/signin?error=rate_limited')

    def test_suspended_google_account_fails_closed(self):
        b = self.browser()
        self.google_sign_in(b)
        self.app.get_authority()._db.execute("UPDATE accounts SET status='suspended'")
        again = self.browser()
        response = self.google_sign_in(again)
        self.assertEqual(response.location, '/#/signin?error=signin_failed')
        self.assertFalse(b.get('/api/auth/session').json['signed_in'])


class LinkingAttackTests(AccountRouteCase):
    def setUp(self):
        super().setUp()
        self.organizer = self.browser()
        self.bootstrap(self.organizer)
        self.bootstrap(self.organizer, meal_id='m2')  # organizer cookie now holds m2
        self.organizer_m1 = self.browser()
        self.bootstrap(self.organizer_m1, meal_id='m3')

    def test_associate_requires_both_credentials(self):
        diner = self.browser()
        self.redeem(diner, self.invite(self.organizer, 'D1', meal_id='m2'), meal_id='m2')
        self.assertEqual(diner.post('/api/meals/m2/associate-account').error, 'invalid_session')
        signed_in = self.browser()
        signed_in.register()
        self.assertEqual(signed_in.post('/api/meals/m2/associate-account').error, 'invalid_session')
        # Body must be exactly {}.
        diner.register(email='dan@example.com')
        bad_body = diner.post('/api/meals/m2/associate-account', {'participant_id': 'O'})
        self.assertEqual(bad_body.error, 'invalid_input')

    def test_guest_cookie_for_another_meal_cannot_bind(self):
        diner = self.browser()
        self.redeem(diner, self.invite(self.organizer, 'D1', meal_id='m2'), meal_id='m2')
        diner.register(email='dan@example.com')
        response = diner.post('/api/meals/m3/associate-account')
        self.assertEqual((response.status, response.error), (401, 'invalid_session'))

    def test_seat_held_by_another_account(self):
        first = self.browser()
        token = self.invite(self.organizer, 'D1', meal_id='m2')
        self.redeem(first, token, meal_id='m2')
        first.register(email='first@example.com')
        copied = first.guest
        self.assertEqual(first.post('/api/meals/m2/associate-account').status, 200)
        # A copy of first's guest cookie in a second account's browser cannot take the seat.
        thief = self.browser()
        thief.register(email='thief@example.com')
        stolen = thief.post('/api/meals/m2/associate-account', cookies={'settletable_session': copied})
        self.assertEqual((stolen.status, stolen.error), (409, 'membership_conflict'))

    def test_bearer_cannot_associate_with_account_cookie(self):
        diner = self.browser()
        self.redeem(diner, self.invite(self.organizer, 'D1', meal_id='m2'), meal_id='m2')
        diner.register(email='dan@example.com')
        bearer = {'HTTP_AUTHORIZATION': f'Bearer {diner.guest}'}
        # A request carrying the account cookie must pass the Origin check even with a bearer.
        no_origin = diner.post('/api/meals/m2/associate-account', cookies={'settletable_session': None},
                               headers=bearer)
        self.assertEqual((no_origin.status, no_origin.error), (403, 'origin_mismatch'))
        # With a matching Origin the bearer wins and the account cookie is ignored entirely.
        response = diner.post('/api/meals/m2/associate-account', cookies={'settletable_session': None},
                              headers={**bearer, 'HTTP_ORIGIN': 'http://localhost:8000'})
        self.assertEqual(response.error, 'invalid_session')

    def test_organizer_reissue_evicts_bound_account(self):
        diner = self.browser()
        diner.register(email='dan@example.com')
        self.redeem(diner, self.invite(self.organizer, 'D1', meal_id='m2'), meal_id='m2')
        self.assertEqual(self.snapshot(diner, meal_id='m2', cookies={'settletable_session': None}).status, 200)
        # The organizer re-invites the seat (re-key): the bound account loses it (Phase 1 I6).
        replacement = self.browser()
        self.redeem(replacement, self.invite(self.organizer, 'D1', meal_id='m2'), meal_id='m2')
        self.assertEqual(self.snapshot(diner, meal_id='m2', cookies={'settletable_session': None}).status, 401)
        self.assertEqual(self.snapshot(replacement, meal_id='m2').json['current_participant_id'], 'D1')

    def test_conflict_does_not_block_sign_out_or_redeem(self):
        diner = self.browser()
        diner.register(email='dan@example.com')
        self.redeem(diner, self.invite(self.organizer, 'D1', meal_id='m2'), meal_id='m2')
        conflicted = {'settletable_session': self.organizer.guest}
        self.assertEqual(self.snapshot(diner, meal_id='m2', cookies=conflicted).status, 409)
        self.assertEqual(diner.post('/api/auth/logout', cookies=conflicted).status, 200)

    def test_no_token_in_any_body(self):
        b = self.browser()
        bodies = [b.register(email='t@example.com').body, b.login(email='t@example.com').body,
                  b.get('/api/auth/session').body]
        token = b.account
        bodies.append(self.redeem(b, self.invite(self.organizer, 'D1', meal_id='m2'), meal_id='m2').body)
        bodies.append(self.snapshot(b, meal_id='m2').body)
        for body in bodies:
            self.assertNotIn(token.encode(), body)


class AccountOnlyRouteSweepTests(AccountRouteCase):
    """Every authenticated meal route accepts an account-only credential without failing open or crashing."""

    def test_organizer_routes_with_account_cookie_only(self):
        organizer = self.browser()
        organizer.register(email='olivia@example.com', name='Olivia')
        self.bootstrap(organizer)
        diner = self.browser()
        self.redeem(diner, self.invite(organizer, 'D1'))
        # A signed-in bootstrap links the seat and leaves no guest cookie behind.
        self.assertIsNone(organizer.guest)
        routes = (
            ('GET', '/api/meals/m1/snapshot', None),
            ('POST', '/api/meals/m1/invitations', {'participant_id': 'D2', 'invite_ttl': 600}),
            ('GET', '/api/meals/m1/join-requests', None),
            ('POST', '/api/meals/m1/organizer-claims', {'claim_ttl': 600}),
            ('GET', '/api/meals/m1/receipt/photo', None),
            ('GET', '/api/meals/m1/export/notion', None),
            ('GET', '/api/meals/m1/checkout-demo', None),
            ('GET', '/api/meals/m1/payment-watch', None),
            ('GET', '/api/meals/m1/participants/D1/payment-simulation', None),
            ('POST', '/api/meals/m1/apply', {'kind': 'ReviewReceipt'}),
        )
        for method, path, body in routes:
            with self.subTest(path=path):
                response = organizer.request(method, path, body)
                self.assertNotIn(response.status, (401, 500), (path, response.json))
        stranger = self.browser()
        stranger.register(email='sam@example.com', name='Sam')
        for method, path, body in routes:
            with self.subTest(stranger=path):
                self.assertEqual(stranger.request(method, path, body).status, 401)


class HygieneTests(AccountRouteCase):
    def test_logs_redact_tokens_code_and_state(self):
        b = self.browser()
        self.google_sign_in(b)
        joined = '\n'.join(self.logs)
        self.assertIn('/api/auth/google/callback?state=[REDACTED]&code=[REDACTED]', joined)
        self.assertNotIn('4/0AbCdEf-code', joined)
        self.assertNotIn(CLIENT_SECRET, joined)
        line = redact_log_string('Cookie: settletable_account=abc_DEF-123; settletable_oauth=1.a.b.c')
        self.assertEqual(line, 'Cookie: settletable_account=[REDACTED]; settletable_oauth=[REDACTED]')
        self.assertNotIn('hunter2', redact_log_string('{"password": "hunter2", "new_password": "hunter2"}'))

    def test_secret_never_leaves(self):
        b = self.browser()
        responses = [b.google_start(), b.get('/api/public-config'), b.get('/api/auth/session')]
        responses.append(self.google_sign_in(b))
        for response in responses:
            self.assertNotIn(CLIENT_SECRET.encode(), response.body)
            self.assertNotIn(CLIENT_SECRET, json.dumps(response.header_list))
        self.assertNotIn(CLIENT_SECRET, repr(self.app.account_config))
        self.assertNotIn(CLIENT_SECRET, repr(self.app.google_client.config))

    def test_redirects_are_local_and_fixed(self):
        for code in accounts.REDIRECT_ERRORS:
            location = self.app._signin_error_redirect(code)[1][0][1]
            self.assertTrue(location.startswith('/#/signin?error='))
        with self.assertRaises(ValueError):
            self.app._signin_error_redirect('https://evil.example')
        with self.assertRaises(ValueError):
            accounts.OidcError('arbitrary text')


class RateLimiterTests(AccountRouteCase):
    def test_sliding_window_and_key_bound(self):
        clock = Clock(1000.0)
        limiter = accounts.RateLimiter({'b': (2, 10)}, clock=clock, max_keys=3)
        self.assertEqual([limiter.hit('b', 'ip') for _ in range(3)], [0, 0, 10])
        clock.now += 10
        self.assertEqual(limiter.hit('b', 'ip'), 0)
        for i in range(5):
            limiter.hit('b', f'other-{i}')
        self.assertLessEqual(len(limiter._hits), 3)


class ReviewRegressionTests(AccountRouteCase):
    """Regressions for the independent review findings (M1, m1-m6 and nits)."""

    def test_ipv6_clients_are_limited_per_64(self):
        statuses = [self.browser(remote_addr=f'2001:db8::{i:x}').register(email=f'v6-{i}@example.com').status
                    for i in range(1, 8)]
        self.assertEqual(statuses[:5], [201] * 5)
        self.assertEqual(statuses[5:], [429, 429])
        self.assertEqual(accounts.limiter_key('2001:db8:0:0:ffff::1'), '2001:db8::/64')
        self.assertEqual(accounts.limiter_key('::ffff:10.0.0.1'), '10.0.0.1')
        self.assertEqual(accounts.limiter_key('10.0.0.1'), '10.0.0.1')

    def test_global_scrypt_budget(self):
        statuses = [self.browser(remote_addr=f'10.50.{i // 200}.{i % 200}').login(email=f'nobody{i}@example.com').status
                    for i in range(61)]
        self.assertEqual(statuses[:60], [401] * 60)
        self.assertEqual(statuses[60], 429)
        # Routes that never hash are not part of the shared budget.
        self.assertEqual(self.browser(remote_addr='10.60.0.1').get('/api/auth/session').status, 200)

    def test_saturated_hasher_fails_fast_with_503(self):
        from settletable.identity import ScryptHasher
        gate = ScryptHasher._gate
        self.app.close()
        self.app = self.make_app()
        self.app.password_hasher = ScryptHasher(n=2 ** 8, r=8, p=1, wait_seconds=0.05)
        self.app.close()
        held = [gate.acquire(timeout=1), gate.acquire(timeout=1)]
        try:
            response = self.browser().register(email='busy@example.com')
        finally:
            for ok in held:
                if ok:
                    gate.release()
        self.assertEqual((response.status, response.error), (503, 'busy'))
        self.assertEqual(response.headers.get('Retry-After'), '1')
        from settletable.transport import SettleTableApp
        default = SettleTableApp(self.db_path, account_config=None)
        self.addCleanup(default.close)
        self.assertEqual(default.password_hasher.wait_seconds, 0.5)

    def test_callback_rate_limit_and_single_use_state(self):
        b = self.browser()
        query = parse_qs(urlparse(b.google_start().location).query)
        self.fake_google.nonce = query['nonce'][0]
        pending = b.jar[accounts.OAUTH_COOKIE]
        state = query['state'][0]
        self.assertEqual(b.get(f'{accounts.CALLBACK_PATH}?state={state}&code=c').location, '/')
        # A non-browser client replaying the same cookie and state gets nothing, and no exchange.
        calls = len(self.fake_google.calls)
        replay = self.browser().get(f'{accounts.CALLBACK_PATH}?state={state}&code=c',
                                    cookies={accounts.OAUTH_COOKIE: pending})
        self.assertEqual(replay.location, '/#/signin?error=google_state_mismatch')
        self.assertEqual(len(self.fake_google.calls), calls)
        for _ in range(30):
            self.browser(remote_addr='10.7.7.7').get(f'{accounts.CALLBACK_PATH}?state=x')
        limited = self.browser(remote_addr='10.7.7.7').get(f'{accounts.CALLBACK_PATH}?state=x')
        self.assertEqual(limited.location, '/#/signin?error=rate_limited')
        self.assertIn('Max-Age=0', limited.set_cookies[accounts.OAUTH_COOKIE])

    def test_too_many_query_fields_is_a_clean_failure(self):
        b = self.browser()
        b.google_start()
        response = b.get(accounts.CALLBACK_PATH + '?' + '&'.join(f'p{i}=1' for i in range(12)))
        self.assertEqual((response.status, response.location), (302, '/#/signin?error=google_state_mismatch'))
        self.assertIn('Max-Age=0', response.set_cookies[accounts.OAUTH_COOKIE])

    def test_http_protocol_errors_map_to_exchange_failed(self):
        import http.client
        from unittest import mock

        class Opener:
            def open(self, request, timeout):
                raise http.client.IncompleteRead(b'partial')

        with mock.patch('urllib.request.build_opener', return_value=Opener()):
            with self.assertRaises(accounts.OidcError) as caught:
                accounts._https_post(accounts.GOOGLE_TOKEN_URL, b'x', {}, 1)
        self.assertEqual(caught.exception.code, 'google_exchange_failed')

    def test_exchange_opener_ignores_proxy_env_and_redirects(self):
        from unittest import mock
        captured = {}

        def fake_build(*handlers):
            captured['handlers'] = handlers
            raise OSError('stop')

        with mock.patch('urllib.request.build_opener', side_effect=fake_build):
            with self.assertRaises(OSError):
                accounts._https_post(accounts.GOOGLE_TOKEN_URL, b'x', {}, 1)
        kinds = [type(h).__name__ for h in captured['handlers']]
        self.assertEqual(kinds, ['ProxyHandler', 'HTTPSHandler', '_NoRedirect'])
        self.assertEqual(captured['handlers'][0].proxies, {})
        self.assertIsNone(accounts._NoRedirect().redirect_request(None, None, 302, '', {}, 'https://x'))

    def test_public_create_account_check_failure_releases_idempotency_key(self):
        from unittest import mock
        from settletable.authority import Authority, AuthorityError
        from account_route_support import public_gate
        app = self.make_app(public_gate=public_gate(self.clock))
        b = self.browser(app)
        b.register(email='pub@example.com')
        body = {'meal_title': 'Lunch', 'organizer_name': 'Pub', 'diners': ['Ann'], 'idempotency_key': 'k-1'}
        with mock.patch.object(Authority, 'authenticate_account', side_effect=AuthorityError('busy')):
            first = b.post('/api/meals/public-create', body)
        self.assertEqual((first.status, first.error), (503, 'busy'))
        retry = b.post('/api/meals/public-create', body)
        self.assertEqual(retry.status, 201, retry.json)

    def test_logout_all_with_dead_cookie_clears_it(self):
        b = self.browser()
        b.register()
        token = b.account
        b.post('/api/auth/logout')
        response = self.browser().post('/api/auth/logout-all', cookies={accounts.ACCOUNT_COOKIE: token})
        self.assertEqual((response.status, response.error), (401, 'invalid_session'))
        self.assertIn('Max-Age=0', response.set_cookies[accounts.ACCOUNT_COOKIE])

    def test_duplicate_or_unprefixed_account_cookies_are_ignored(self):
        victim = self.browser()
        victim.register(email='victim@example.com')
        attacker = self.browser()
        attacker.register(email='attacker@example.com')
        header = f'{accounts.ACCOUNT_COOKIE}={victim.account}; {accounts.ACCOUNT_COOKIE}={attacker.account}'
        response = self.browser().get('/api/auth/session', headers={'HTTP_COOKIE': header})
        self.assertFalse(response.json['signed_in'])
        # A tossed cookie without the __Host- prefix is never read.
        tossed = self.browser().get('/api/auth/session', headers={'HTTP_COOKIE': f'settletable_account={attacker.account}'})
        self.assertFalse(tossed.json['signed_in'])
        self.assertEqual(accounts.single_cookie('a=1; b=2', 'b'), '2')
        self.assertIsNone(accounts.single_cookie('b=; a=1', 'b'))

    def test_bearer_cannot_skip_origin_check_on_auth_routes(self):
        b = self.browser()
        b.register()
        response = b.post('/api/auth/logout-all', headers={'HTTP_ORIGIN': 'https://evil.example',
                                                           'HTTP_AUTHORIZATION': 'Bearer junk'})
        self.assertEqual((response.status, response.error), (403, 'origin_mismatch'))
        self.assertTrue(b.get('/api/auth/session').json['signed_in'])

    def test_non_ascii_nonce_and_bad_email_from_google(self):
        b = self.browser()
        start = b.google_start()
        query = parse_qs(urlparse(start.location).query)
        self.fake_google.nonce = query['nonce'][0]
        self.fake_google.claims = self.fake_google.good_claims(nonce='\ud800' + 'a' * 42)
        failed = b.get(f"{accounts.CALLBACK_PATH}?state={query['state'][0]}&code=c")
        self.assertEqual(failed.location, '/#/signin?error=google_token_invalid')
        signed = self.browser()
        response = self.google_sign_in(signed, email='not an address', sub='sub-bad-email')
        self.assertEqual(response.location, '/')
        account = signed.get('/api/auth/session').json['account']
        self.assertEqual((account['email'], account['email_verified']), (None, False))

    def test_none_account_config_forces_accounts_off(self):
        from unittest import mock
        with mock.patch.dict('os.environ', {'SETTLETABLE_ACCOUNTS_ENABLED': '1'}):
            self.assertIsNone(self.make_app(account_config=None).account_config)


class ReReviewRegressionTests(AccountRouteCase):
    """Regressions for the re-review findings (MINOR-1, MINOR-2)."""

    def forged_cookie(self, state='s' * 43):
        return f"{int(self.clock())}.{state}.{'n' * 43}.{'v' * 64}.{'m' * 43}"

    def test_forged_oauth_cookie_never_reaches_the_state_store(self):
        for i in range(50):
            state = f'{i:043d}'
            response = self.browser(remote_addr=f'10.70.0.{i}').get(f'{accounts.CALLBACK_PATH}?state={state}&error=x',
                                          cookies={accounts.OAUTH_COOKIE: self.forged_cookie(state)})
            self.assertEqual(response.location, '/#/signin?error=google_state_mismatch')
        self.assertEqual(self.app._used_oauth_states, {})
        # A cookie signed by another process (or before a restart) is equally refused.
        other = self.make_app()
        b = self.browser(other)
        query = parse_qs(urlparse(b.google_start().location).query)
        moved = self.browser().get(f"{accounts.CALLBACK_PATH}?state={query['state'][0]}&code=c",
                                   cookies={accounts.OAUTH_COOKIE: b.jar[accounts.OAUTH_COOKIE]})
        self.assertEqual(moved.location, '/#/signin?error=google_state_mismatch')
        self.assertEqual(self.fake_google.calls, [])
        # A genuine sign-in still works.
        self.assertEqual(self.google_sign_in(self.browser()).location, '/')

    def test_full_state_store_evicts_oldest(self):
        for i in range(10000):
            self.app._used_oauth_states[f'old-{i}'] = self.clock() + 600
        self.assertEqual(self.google_sign_in(self.browser()).location, '/')
        self.assertEqual(len(self.app._used_oauth_states), 10000)
        self.assertNotIn('old-0', self.app._used_oauth_states)

    def test_requests_that_never_hash_do_not_spend_the_global_budget(self):
        for i in range(70):
            ip = f'10.80.{i // 200}.{i % 200}'
            self.assertEqual(self.browser(remote_addr=ip).post('/api/auth/password', {
                'current_password': 'x', 'new_password': 'y'}).status, 401)
            self.assertEqual(self.browser(remote_addr=ip).post('/api/auth/login', {'junk': 1}).status, 400)
        self.browser().register()
        self.assertEqual(self.browser(remote_addr='10.90.0.1').login().status, 200)

    def test_junk_account_cookie_cannot_drain_the_global_budget(self):
        for i in range(70):
            response = self.browser(remote_addr=f'10.81.{i // 200}.{i % 200}').post(
                '/api/auth/password', {'current_password': 'x', 'new_password': 'y'},
                cookies={accounts.ACCOUNT_COOKIE: f'{i:043d}'})
            self.assertEqual((response.status, response.error), (401, 'invalid_session'))
        self.browser().register()
        self.assertEqual(self.browser(remote_addr='10.91.0.1').login().status, 200)
