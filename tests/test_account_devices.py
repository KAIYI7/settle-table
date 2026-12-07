"""Signed-in devices and "Sign out other devices" (.scratch/account-phase4/SPEC.md §5)."""
import threading
import unittest

from settletable import accounts, identity
from settletable.authority import AccountCredential, Authority, AuthorityError
from account_route_support import AccountRouteCase, Browser
from test_account_identity import FAST, PASSWORD, AccountTestCase

CHROME_WINDOWS = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) '
                  'Chrome/131.0.0.0 Safari/537.36')
CHROME_ANDROID = ('Mozilla/5.0 (Linux; Android 14; 23113RKC6G) AppleWebKit/537.36 (KHTML, like Gecko) '
                  'Chrome/131.0.6778.135 Mobile Safari/537.36')
SAFARI_IPHONE = ('Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) '
                 'Version/18.1 Mobile/15E148 Safari/604.1')


class DeviceLabelTests(unittest.TestCase):
    def test_common_browsers(self):
        cases = {
            CHROME_WINDOWS: 'Chrome on Windows',
            CHROME_ANDROID: 'Chrome on Android',
            SAFARI_IPHONE: 'Safari on iOS',
            'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) '
            'Version/18.1 Safari/605.1.15': 'Safari on macOS',
            'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) '
            'Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0': 'Edge on Windows',
            'Mozilla/5.0 (X11; Linux x86_64; rv:133.0) Gecko/20100101 Firefox/133.0': 'Firefox on Linux',
            'Mozilla/5.0 (Linux; Android 14; SAMSUNG SM-S918B) AppleWebKit/537.36 (KHTML, like Gecko) '
            'SamsungBrowser/26.0 Chrome/122.0.0.0 Mobile Safari/537.36': 'Samsung Internet on Android',
            'Mozilla/5.0 (iPad; CPU OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) '
            'CriOS/131.0 Mobile/15E148 Safari/604.1': 'Chrome on iPadOS',
            'Mozilla/5.0 (X11; CrOS x86_64 14541.0.0) AppleWebKit/537.36 (KHTML, like Gecko) '
            'Chrome/131.0.0.0 Safari/537.36': 'Chrome on ChromeOS',
            'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) '
            'Chrome/131.0.0.0 Safari/537.36 OPR/115.0.0.0': 'Opera on Windows',
            'curl/8.5.0': None,
            '': None,
            None: None,
            'Mozilla/5.0 (Windows NT 10.0) SomeApp/1.0': 'Windows device',
            '<script>alert(1)</script> Chrome/1': 'Chrome',
        }
        for agent, label in cases.items():
            with self.subTest(agent=agent):
                self.assertEqual(identity.device_label(agent), label)
                self.assertTrue(label is None or label in identity.DEVICE_LABELS)

    def test_oversized_agent_is_bounded(self):
        self.assertEqual(identity.device_label('x' * 100000 + CHROME_WINDOWS), None)


class SessionListTests(AccountTestCase):
    def sign_in(self, label=None):
        return AccountCredential(self.authority.sign_in_with_password('alice@example.com', PASSWORD,
                                                                      device_label=label).token)

    def test_lists_live_sessions_current_first(self):
        first = AccountCredential(self.register(device_label='Chrome on Windows').token)
        self.now += 60
        second = self.sign_in('Safari on iOS')
        self.now += 60
        third = self.sign_in()
        self.authority.revoke_account_session(third)
        listed = self.authority.list_account_sessions(first)
        self.assertEqual([(s.current, s.device) for s in listed],
                         [(True, 'Chrome on Windows'), (False, 'Safari on iOS')])
        self.assertEqual(listed[0].created_at, 10_000.0)
        self.assertEqual(listed[1].expires_at, 10_060.0 + 2592000)
        self.assertEqual([s.current for s in self.authority.list_account_sessions(second)], [True, False])

    def test_other_accounts_and_expired_sessions_are_not_listed(self):
        mine = AccountCredential(self.register().token)
        self.authority.register_password_account('bob@example.com', PASSWORD, 'Bob')
        self.authority.sign_in_with_password('alice@example.com', PASSWORD, session_ttl=300)
        self.now += 301
        self.assertEqual(len(self.authority.list_account_sessions(mine)), 1)

    def test_no_secret_fields(self):
        token = AccountCredential(self.register().token)
        info = self.authority.list_account_sessions(token)[0]
        self.assertEqual(set(type(info).__slots__), {'current', 'device', 'created_at', 'last_active_at', 'expires_at'})

    def test_rejects_unknown_labels(self):
        self.assertCode('invalid_input', self.register, device_label='<b>evil</b>')
        self.register()
        self.assertCode('invalid_input', self.authority.sign_in_with_password, 'alice@example.com', PASSWORD,
                        device_label='Netscape on BeOS')
        self.assertCode('invalid_input', self.authority.sign_in_with_verified_identity, 'google', 'sub',
                        email=None, email_verified=False, display_name='G', device_label=42)

    def test_stored_label_outside_vocabulary_is_hidden(self):
        token = AccountCredential(self.register().token)
        with self.db() as db:
            db.execute("UPDATE account_sessions SET device_label='<img src=x>'")
            db.commit()
        self.assertIsNone(self.authority.list_account_sessions(token)[0].device)

    def test_dead_session_cannot_list(self):
        token = AccountCredential(self.register().token)
        self.authority.revoke_account_session(token)
        self.assertCode('invalid_session', self.authority.list_account_sessions, token)
        self.assertCode('invalid_session', self.authority.list_account_sessions, AccountCredential('x' * 43))

    # Review of PR #76: the current session is never cut off by the list limit.
    def test_current_session_survives_the_list_limit(self):
        token = AccountCredential(self.register(device_label='Chrome on Windows').token)
        with self.db() as db:
            account_id, expires = db.execute('SELECT account_id, expires_at FROM account_sessions').fetchone()
            for index in range(25):  # more than the cap, all more recently active than this device
                db.execute('''INSERT INTO account_sessions (verifier, account_id, created_at, last_active_at,
                    expires_at, revoked) VALUES (?, ?, ?, ?, ?, 0)''',
                    (bytes([index]) * 32, account_id, self.now, self.now + 100 + index, expires))
            db.commit()
        listed = self.authority.list_account_sessions(token)
        self.assertEqual(len(listed), 20)
        self.assertEqual((listed[0].current, listed[0].device), (True, 'Chrome on Windows'))
        self.assertEqual(sum(s.current for s in listed), 1)

    # Review of PR #76: a database from before this change gains the column once.
    def test_database_without_device_column_is_migrated(self):
        self.register()
        self.authority.close()
        with self.db() as db:
            db.execute('ALTER TABLE account_sessions DROP COLUMN device_label')
            db.commit()
        for _ in range(2):
            self.authority = self.open()
            token = AccountCredential(self.authority.sign_in_with_password(
                'alice@example.com', PASSWORD, device_label='Firefox on Linux').token)
            self.authority.close()
        self.authority = self.open()
        devices = [s.device for s in self.authority.list_account_sessions(token)]
        self.assertEqual(devices, ['Firefox on Linux', None, 'Firefox on Linux'])

    # Re-review of PR #76: server threads open their Authority lazily, so the first requests
    # after a deploy may all migrate an old database at once. None of them may fail.
    def test_concurrent_startup_migrates_an_old_database(self):
        self.register()
        self.authority.close()
        for round_number in range(10):
            with self.subTest(round=round_number):
                with self.db() as db:
                    db.execute('ALTER TABLE account_sessions DROP COLUMN device_label')
                    db.commit()
                barrier = threading.Barrier(4)
                outcomes = []

                def start():
                    barrier.wait(timeout=10)
                    try:
                        Authority(self.path, clock=lambda: self.now, password_hasher=FAST).close()
                        outcomes.append('ok')
                    except AuthorityError as error:
                        outcomes.append(error.code)

                threads = [threading.Thread(target=start) for _ in range(4)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(timeout=30)
                self.assertEqual(outcomes, ['ok'] * 4)
                with self.db() as db:
                    columns = {row[1] for row in db.execute('PRAGMA table_info(account_sessions)')}
                self.assertIn('device_label', columns)


class SignOutOthersTests(AccountTestCase):
    def test_keeps_current_and_revokes_the_rest(self):
        grant = self.register()
        here = AccountCredential(grant.token)
        others = [AccountCredential(self.authority.sign_in_with_password('alice@example.com', PASSWORD).token)
                  for _ in range(3)]
        bob = AccountCredential(self.authority.register_password_account('bob@example.com', PASSWORD, 'Bob').token)
        self.assertEqual(self.authority.revoke_other_account_sessions(here), 3)
        self.authority.authenticate_account(here)
        self.authority.authenticate_account(bob)
        for other in others:
            self.assertCode('invalid_session', self.authority.authenticate_account, other)
        self.assertEqual(self.authority.revoke_other_account_sessions(here), 0)
        with self.db() as db:
            rows = db.execute("SELECT event FROM account_audit_events WHERE event='signed_out_other_devices'").fetchall()
        self.assertEqual(len(rows), 1)  # the no-op second call records nothing

    def test_dead_session_cannot_sign_out_others(self):
        here = AccountCredential(self.register().token)
        other = AccountCredential(self.authority.sign_in_with_password('alice@example.com', PASSWORD).token)
        self.authority.revoke_account_session(here)
        self.assertCode('invalid_session', self.authority.revoke_other_account_sessions, here)
        self.authority.authenticate_account(other)

    def test_failure_before_commit_revokes_nothing(self):
        here = AccountCredential(self.register().token)
        other = AccountCredential(self.authority.sign_in_with_password('alice@example.com', PASSWORD).token)

        def hook(stage):
            if stage == 'before_commit':
                raise OSError('injected')

        failing = Authority(self.path, clock=lambda: self.now, password_hasher=FAST, failure_hook=hook)
        self.addCleanup(failing.close)
        self.assertCode('storage_error', failing.revoke_other_account_sessions, here)
        self.authority.authenticate_account(other)

    def test_failure_after_commit_is_uncertain_but_applied(self):
        here = AccountCredential(self.register().token)
        other = AccountCredential(self.authority.sign_in_with_password('alice@example.com', PASSWORD).token)

        def hook(stage):
            if stage == 'after_commit':
                raise OSError('injected')

        failing = Authority(self.path, clock=lambda: self.now, password_hasher=FAST, failure_hook=hook)
        self.addCleanup(failing.close)
        self.assertCode('commit_uncertain', failing.revoke_other_account_sessions, here)
        self.authority.authenticate_account(here)
        self.assertCode('invalid_session', self.authority.authenticate_account, other)
        with self.db() as db:
            rows = db.execute("SELECT COUNT(*) FROM account_audit_events "
                              "WHERE event='signed_out_other_devices'").fetchone()[0]
        self.assertEqual(rows, 1)

    # Review of PR #76: expired sessions are not signed-in devices, so they are not counted.
    def test_expired_sessions_are_not_counted_or_audited(self):
        here = AccountCredential(self.register().token)
        for _ in range(2):
            self.authority.sign_in_with_password('alice@example.com', PASSWORD, session_ttl=300)
        self.now += 301  # both short sessions have expired but are still stored
        self.assertEqual(len(self.authority.list_account_sessions(here)), 1)
        self.assertEqual(self.authority.revoke_other_account_sessions(here), 0)
        live = AccountCredential(self.authority.sign_in_with_password('alice@example.com', PASSWORD).token)
        for _ in range(2):
            self.authority.sign_in_with_password('alice@example.com', PASSWORD, session_ttl=300)
        self.now += 301
        self.assertEqual(self.authority.revoke_other_account_sessions(here), 1)
        self.assertCode('invalid_session', self.authority.authenticate_account, live)
        with self.db() as db:
            rows = db.execute("SELECT COUNT(*) FROM account_audit_events "
                              "WHERE event='signed_out_other_devices'").fetchone()[0]
        self.assertEqual(rows, 1)  # only the call that ended a live session is recorded

    # D3 under concurrency: two devices press the button at the same moment.
    def test_two_devices_racing_leave_exactly_one(self):
        self.register()
        for round_number in range(5):
            with self.subTest(round=round_number):
                tokens = [AccountCredential(self.authority.sign_in_with_password('alice@example.com', PASSWORD).token)
                          for _ in range(2)]
                with self.db() as db:
                    db.execute('UPDATE account_sessions SET revoked=1 WHERE verifier NOT IN (?, ?)',
                               tuple(identity.account_session_verifier(t.token) for t in tokens))
                    db.commit()
                results = [None, None]
                barrier = threading.Barrier(2)

                def press(index):
                    authority = Authority(self.path, clock=lambda: self.now, password_hasher=FAST)
                    try:
                        barrier.wait()
                        results[index] = authority.revoke_other_account_sessions(tokens[index])
                    except AuthorityError as error:
                        results[index] = error.code
                    finally:
                        authority.close()

                threads = [threading.Thread(target=press, args=(i,)) for i in range(2)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join()
                self.assertIn(1, results, results)
                self.assertTrue(set(results) <= {1, 'invalid_session', 'busy'}, results)
                alive = []
                for token in tokens:
                    try:
                        self.authority.authenticate_account(token)
                        alive.append(token)
                    except AuthorityError:
                        pass
                self.assertEqual(len(alive), 1, results)


class DeviceRouteTests(AccountRouteCase):
    def device(self, agent):
        browser = self.browser()
        original = browser.request

        def request(method, path, body=None, headers=None, **kw):
            return original(method, path, body, headers={'HTTP_USER_AGENT': agent, **(headers or {})}, **kw)

        browser.request = request
        return browser

    def test_lists_devices_without_secrets(self):
        laptop = self.device(CHROME_WINDOWS)
        self.assertEqual(laptop.register().status, 201)
        phone = self.device(CHROME_ANDROID)
        self.assertEqual(phone.login().status, 200)
        response = laptop.get('/api/auth/sessions')
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        self.assertEqual([(s['current'], s['device']) for s in response.json['sessions']],
                         [(True, 'Chrome on Windows'), (False, 'Chrome on Android')])
        self.assertEqual(set(response.json['sessions'][0]),
                         {'current', 'device', 'created_at', 'last_active_at', 'expires_at'})
        raw = response.body.decode('utf-8')
        for secret in (laptop.account, phone.account, 'alice@example.com', 'Mozilla'):
            self.assertNotIn(secret, raw)

    def test_sign_out_other_devices(self):
        laptop = self.device(CHROME_WINDOWS)
        laptop.register()
        phone = self.device(SAFARI_IPHONE)
        phone.login()
        tablet = self.device(CHROME_ANDROID)
        tablet.login()
        response = phone.post('/api/auth/logout-others', {})
        self.assertEqual((response.status, response.json), (200, {'ok': True, 'revoked': 2}))
        self.assertNotIn(accounts.ACCOUNT_COOKIE, response.set_cookies)
        self.assertTrue(phone.get('/api/auth/session').json['signed_in'])
        for gone in (laptop, tablet):
            self.assertFalse(gone.get('/api/auth/session').json['signed_in'])
        self.assertEqual([s['device'] for s in phone.get('/api/auth/sessions').json['sessions']], ['Safari on iOS'])

    def test_unauthenticated_and_dead_cookies(self):
        browser = self.browser()
        self.assertEqual(browser.get('/api/auth/sessions').status, 401)
        self.assertEqual(browser.post('/api/auth/logout-others', {}).status, 401)
        browser.register()
        token = browser.account
        browser.post('/api/auth/logout', {})
        for method, path in (('GET', '/api/auth/sessions'), ('POST', '/api/auth/logout-others')):
            response = browser.request(method, path, {} if method == 'POST' else None,
                                       cookies={accounts.ACCOUNT_COOKIE: token})
            self.assertEqual((response.status, response.error), (401, 'invalid_session'))
            self.assertIn('Max-Age=0', response.set_cookies[accounts.ACCOUNT_COOKIE])

    def test_bearer_requests_stay_guest_only(self):
        browser = self.browser()
        browser.register()
        response = browser.get('/api/auth/sessions', headers={'HTTP_AUTHORIZATION': 'Bearer ' + 'a' * 43})
        self.assertEqual(response.status, 401)

    def test_post_rules(self):
        browser = self.browser()
        browser.register()
        self.assertEqual(browser.post('/api/auth/logout-others', {'all': True}).error, 'invalid_input')
        self.assertEqual(browser.post('/api/auth/logout-others', {},
                                      headers={'HTTP_X_SETTLETABLE_ACTION': ''}).status, 400)
        self.assertEqual(browser.post('/api/auth/logout-others', {},
                                      headers={'HTTP_ORIGIN': 'https://evil.example'}).status, 403)
        self.assertEqual(browser.get('/api/auth/logout-others').status, 404)
        self.assertEqual(browser.post('/api/auth/sessions', {}).status, 404)
        self.assertTrue(browser.get('/api/auth/session').json['signed_in'])

    def test_off_when_accounts_disabled(self):
        app = self.make_app(account_config=None)
        browser = Browser(app)
        self.assertEqual(browser.get('/api/auth/sessions').status, 404)
        self.assertEqual(browser.post('/api/auth/logout-others', {}).status, 404)

    def test_google_sign_in_records_the_device(self):
        browser = self.device(SAFARI_IPHONE)
        self.assertEqual(self.google_sign_in(browser).location, '/')
        self.assertEqual([s['device'] for s in browser.get('/api/auth/sessions').json['sessions']], ['Safari on iOS'])


if __name__ == '__main__':
    unittest.main()
