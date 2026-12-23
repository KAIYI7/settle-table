"""Password reset by email (.scratch/password-reset/SPEC.md)."""
from contextlib import closing
import email as email_package
import email.policy
import re
import smtplib
import socket
import sqlite3
import ssl
import threading
import time
import unittest
from unittest import mock

from settletable import accounts, identity, mailer
from settletable.authority import AccountCredential, Authority, AuthorityError
from settletable.erasure import delete_account_rows, plan_account
from account_route_support import FAST, ORIGIN, AccountRouteCase
from test_account_identity import PASSWORD, AccountTestCase

NEW = 'quiet meadow compass 77'
OTHER = 'amber kettle window 58'
EMAIL = 'alice@example.com'
LINK_RE = re.compile(re.escape(ORIGIN) + r'/#/reset-password\?token=([A-Za-z0-9_-]{43})\n')


class ResetAuthorityTests(AccountTestCase):
    def setUp(self):
        super().setUp()
        self.grant = self.register()

    def begin(self, email=EMAIL):
        return self.authority.begin_password_reset(email)

    def rows(self):
        with self.db() as db:
            return db.execute('SELECT * FROM account_password_resets').fetchall()

    def test_reset_changes_password_and_ends_every_session(self):
        second = self.authority.sign_in_with_password(EMAIL, PASSWORD)
        bob = self.register('bob@example.com', PASSWORD, 'Bob')
        token = self.begin(' Alice@Example.com ').token
        # Asking for a link changes nothing.
        self.authority.authenticate_account(AccountCredential(self.grant.token))
        self.assertEqual(self.authority.complete_password_reset(token, NEW), EMAIL)
        for ended in (self.grant, second):
            self.assertCode('invalid_session', self.authority.authenticate_account, AccountCredential(ended.token))
        self.assertCode('invalid_credentials', self.authority.sign_in_with_password, EMAIL, PASSWORD)
        self.assertEqual(self.authority.sign_in_with_password(EMAIL, NEW).account_id, self.grant.account_id)
        # Another account is untouched.
        self.authority.authenticate_account(AccountCredential(bob.token))
        self.authority.sign_in_with_password('bob@example.com', PASSWORD)

    def test_only_a_digest_is_stored_and_nothing_prints_the_token(self):
        grant = self.begin()
        self.assertNotIn(grant.token, repr(grant))
        self.assertNotIn(EMAIL, repr(grant))
        dump = repr(self.rows())
        self.assertNotIn(grant.token, dump)
        self.assertEqual(self.rows()[0][0], identity.password_reset_verifier(grant.token))
        # Domain separation: a reset token is no session, and the other way round.
        self.assertNotEqual(identity.account_session_verifier(grant.token), self.rows()[0][0])
        self.assertCode('invalid_session', self.authority.authenticate_account, AccountCredential(grant.token))
        self.assertCode('invalid_reset_link', self.authority.complete_password_reset, self.grant.token, NEW)

    def test_link_works_once(self):
        token = self.begin().token
        self.authority.complete_password_reset(token, NEW)
        self.assertCode('invalid_reset_link', self.authority.complete_password_reset, token, OTHER)
        self.assertCode('invalid_reset_link', self.authority.check_password_reset, token)
        self.authority.sign_in_with_password(EMAIL, NEW)

    def test_link_expires(self):
        token = self.begin().token
        self.now += 1799
        self.authority.check_password_reset(token)
        self.now += 1
        self.assertCode('invalid_reset_link', self.authority.check_password_reset, token)
        self.assertCode('invalid_reset_link', self.authority.complete_password_reset, token, NEW)

    def test_using_one_link_ends_the_others(self):
        first, second = self.begin().token, self.begin().token
        self.authority.check_password_reset(first)  # a later email does not end the earlier link
        self.authority.complete_password_reset(second, NEW)
        self.assertCode('invalid_reset_link', self.authority.complete_password_reset, first, OTHER)

    def test_changing_the_password_in_the_app_ends_waiting_links(self):
        token = self.begin().token
        self.authority.change_password(AccountCredential(self.grant.token), PASSWORD, NEW)
        self.assertCode('invalid_reset_link', self.authority.complete_password_reset, token, OTHER)
        self.authority.sign_in_with_password(EMAIL, NEW)

    def test_a_rehash_at_sign_in_does_not_end_a_link(self):
        token = self.begin().token
        self.open(identity.ScryptHasher(n=2 ** 9, r=8, p=1)).sign_in_with_password(EMAIL, PASSWORD)
        self.authority.complete_password_reset(token, NEW)

    def test_bad_tokens(self):
        for bad in ('', 'x', 'x' * 43, 'x' * 44, None, 5, b'x' * 43, 'é' * 43):
            with self.subTest(bad=bad):
                self.assertCode('invalid_reset_link', self.authority.check_password_reset, bad)
                self.assertCode('invalid_reset_link', self.authority.complete_password_reset, bad, NEW)

    def test_password_policy_does_not_use_up_the_link(self):
        token = self.begin().token
        for bad, code in (('short', 'weak_password'), ('password1234', 'weak_password'), (EMAIL, 'weak_password'),
                          ('', 'invalid_password'), ('x' * 129, 'invalid_password')):
            with self.subTest(bad=bad):
                self.assertCode(code, self.authority.complete_password_reset, token, bad)
        self.authority.complete_password_reset(token, NEW)

    def test_no_link_without_a_password_account(self):
        self.authority.sign_in_with_verified_identity(
            'google', 'sub-1', email='gwen@example.com', email_verified=True, display_name='Gwen')
        for email in ('nobody@example.com', 'gwen@example.com'):
            self.assertIsNone(self.begin(email))
        self.assertEqual(self.rows(), [])
        self.assertCode('invalid_email', self.begin, 'not an email')

    def test_suspended_account(self):
        token = self.begin().token
        with self.db() as db:
            db.execute("UPDATE accounts SET status='suspended'")
            db.commit()
        self.assertIsNone(self.begin())
        self.assertCode('invalid_reset_link', self.authority.complete_password_reset, token, NEW)

    def test_same_email_on_a_google_account_is_left_alone(self):
        google = self.authority.sign_in_with_verified_identity(
            'google', 'sub-2', email=EMAIL, email_verified=True, display_name='Alice G')
        self.authority.complete_password_reset(self.begin().token, NEW)
        info = self.authority.authenticate_account(AccountCredential(google.token))
        self.assertEqual(info.providers, ('google',))
        self.assertFalse(self.authority.authenticate_account(AccountCredential(
            self.authority.sign_in_with_password(EMAIL, NEW).token)).email_verified)

    def test_reset_clears_the_sign_in_lock(self):
        for _ in range(10):
            self.assertCode('invalid_credentials', self.authority.sign_in_with_password, EMAIL, 'wrong password!!')
        self.assertCode('login_throttled', self.authority.sign_in_with_password, EMAIL, PASSWORD)
        self.authority.complete_password_reset(self.begin().token, NEW)
        self.authority.sign_in_with_password(EMAIL, NEW)

    def test_limits_per_account(self):
        def sent(count):
            return sum(self.begin() is not None for _ in range(count))
        self.assertEqual(sent(6), 3)
        self.assertIsNone(self.open().begin_password_reset(EMAIL))  # a restart does not reset it
        self.register('bob@example.com')
        self.assertIsNotNone(self.begin('bob@example.com'))  # others are not affected
        self.now += 3600
        self.assertEqual(sent(6), 2)  # five a day
        self.now += 3601
        self.assertEqual(sent(3), 0)
        self.now += 86400
        self.assertEqual(sent(1), 1)
        self.assertEqual(len(self.rows()), 1)  # day-old rows are pruned

    def test_limit_for_the_whole_site(self):
        with mock.patch('settletable.authority._RESETS_TOTAL_PER_DAY', 2):
            self.begin(), self.begin()
            self.register('bob@example.com')
            with self.assertLogs('settletable.authority', 'WARNING') as logs:
                self.assertIsNone(self.begin('bob@example.com'))
            self.assertNotIn('bob', ' '.join(logs.output))
            self.now += 86400
            self.assertIsNotNone(self.begin('bob@example.com'))

    def test_audit(self):
        self.begin('nobody@example.com')
        self.authority.complete_password_reset(self.begin().token, NEW)
        with self.db() as db:
            events = db.execute('SELECT event, account_id, detail FROM account_audit_events ORDER BY id').fetchall()
        self.assertEqual(events[1:], [('password_reset_requested', self.grant.account_id, None),
                                      ('password_reset', self.grant.account_id, None)])

    def test_failed_commit_changes_nothing(self):
        token = self.begin().token

        def fail(stage):
            if stage == 'before_commit':
                raise sqlite3.OperationalError('disk I/O error')
        broken = Authority(self.path, clock=lambda: self.now, password_hasher=FAST, failure_hook=fail)
        self.addCleanup(broken.close)
        self.assertCode('storage_error', broken.complete_password_reset, token, NEW)
        self.authority.authenticate_account(AccountCredential(self.grant.token))
        self.authority.sign_in_with_password(EMAIL, PASSWORD)
        self.authority.complete_password_reset(token, NEW)  # the link is still good

    def race(self, *calls):
        barrier, results = threading.Barrier(len(calls)), [None] * len(calls)

        def run(index, call):
            with closing(Authority(self.path, clock=lambda: self.now, password_hasher=FAST)) as authority:
                barrier.wait(timeout=10)
                try:
                    results[index] = ('ok', call(authority))
                except AuthorityError as error:
                    results[index] = (error.code, None)
        threads = [threading.Thread(target=run, args=item) for item in enumerate(calls)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        return results

    def test_two_uses_of_one_link_at_once(self):
        with mock.patch('settletable.authority._RESETS_PER_HOUR', 99), \
                mock.patch('settletable.authority._RESETS_PER_DAY', 99):
            for number in range(8):
                token = self.begin().token
                choices = (f'{NEW} a{number}', f'{OTHER} b{number}')
                results = self.race(*(lambda a, c=c: a.complete_password_reset(token, c) for c in choices))
                self.assertEqual(sorted(r[0] for r in results), ['invalid_reset_link', 'ok'])
                winner = choices[[r[0] for r in results].index('ok')]
                self.authority.sign_in_with_password(EMAIL, winner)

    def test_old_password_signing_in_during_a_reset_never_stays_signed_in(self):
        password = PASSWORD
        with mock.patch('settletable.authority._RESETS_PER_HOUR', 99), \
                mock.patch('settletable.authority._RESETS_PER_DAY', 99):
            for number in range(8):
                token, new = self.begin().token, f'{NEW} {number}'
                old = password
                reset, signin = self.race(lambda a: a.complete_password_reset(token, new),
                                          lambda a: a.sign_in_with_password(EMAIL, old))
                self.assertEqual(reset[0], 'ok')
                if signin[0] == 'ok':
                    self.assertCode('invalid_session', self.authority.authenticate_account,
                                    AccountCredential(signin[1].token))
                else:
                    self.assertEqual(signin[0], 'invalid_credentials')
                password = new

    def test_deleting_the_account_deletes_its_links(self):
        token = self.begin().token
        with self.db() as db:
            db.execute('PRAGMA foreign_keys=ON')
            delete_account_rows(db, plan_account(db, self.grant.account_id))
            db.commit()
        self.assertEqual(self.rows(), [])
        self.assertCode('invalid_reset_link', self.authority.complete_password_reset, token, NEW)

    def test_an_existing_database_gains_the_table(self):
        with self.db() as db:
            db.execute('DROP TABLE account_password_resets')
            db.commit()
        reopened = self.open()
        self.assertIsNotNone(reopened.begin_password_reset(EMAIL))
        reopened.authenticate_account(AccountCredential(self.grant.token))


class FakeMailer:
    def __init__(self):
        self.sent = []
        self.errors = []
        self.gate = None

    def send(self, to, subject, text):
        if self.gate is not None:
            self.gate.wait(timeout=10)
        if self.errors:
            raise self.errors.pop(0)
        self.sent.append((to, subject, text))


class ResetRouteTests(AccountRouteCase):
    def setUp(self):
        self.mail = FakeMailer()
        super().setUp()
        self.app = self.make_app(mailer=self.mail)
        self.app.mail_worker._retry_wait = 0

    def ask(self, browser, email=EMAIL, **kw):
        response = browser.post('/api/auth/password-reset/request', {'email': email}, **kw)
        self.app.mail_worker.wait_idle()
        return response

    def token(self):
        return LINK_RE.search(self.mail.sent[-1][2]).group(1)

    def complete(self, browser, token, password=NEW, **kw):
        response = browser.post('/api/auth/password-reset/complete', {'token': token, 'new_password': password}, **kw)
        self.app.mail_worker.wait_idle()
        return response

    def test_whole_journey(self):
        phone, laptop = self.browser(), self.browser()
        phone.register(name='Visit evil.example now')
        self.assertIs(laptop.get('/api/public-config').json['password_reset_enabled'], True)
        asked = self.ask(laptop)
        self.assertEqual((asked.status, asked.json), (200, {'ok': True}))
        to, subject, text = self.mail.sent[0]
        self.assertEqual((to, subject), (EMAIL, 'Reset your SettleTable password'))
        self.assertNotIn('evil', text)  # R9
        done = self.complete(laptop, self.token())
        self.assertEqual((done.status, done.json), (200, {'ok': True}))
        self.assertEqual(done.set_cookies, {})  # R5: not signed in
        self.assertEqual(self.mail.sent[1][:2], (EMAIL, 'Your SettleTable password was changed'))
        self.assertNotIn(NEW, self.mail.sent[1][2])
        self.assertNotIn('token=', self.mail.sent[1][2])
        self.assertIs(phone.get('/api/auth/session').json['signed_in'], False)
        self.assertEqual(laptop.login(password=PASSWORD).error, 'invalid_credentials')
        self.assertEqual(laptop.login(password=NEW).status, 200)
        self.assertEqual(self.complete(laptop, LINK_RE.search(text).group(1), OTHER).error, 'invalid_reset_link')

    def test_answer_is_the_same_for_every_address(self):
        self.browser().register()
        google = self.browser()
        self.google_sign_in(google)
        answers = [self.ask(self.browser(remote_addr=f'10.0.0.{i}'), address) for i, address in
                   enumerate((EMAIL, 'nobody@example.com', 'gwen@example.com'))]
        self.assertEqual(len({(a.status, a.body, tuple(a.header_list)) for a in answers}), 1)
        self.assertEqual([m[0] for m in self.mail.sent], [EMAIL])

    def test_answer_does_not_wait_for_the_lookup_or_the_email(self):
        self.browser().register()
        self.mail.gate = threading.Event()
        self.addCleanup(self.mail.gate.set)
        with mock.patch.object(Authority, 'begin_password_reset', autospec=True,
                               side_effect=Authority.begin_password_reset) as begin:
            caller = threading.current_thread()
            threads = []
            begin.side_effect = lambda *a: threads.append(threading.current_thread())
            self.assertEqual(self.browser().post('/api/auth/password-reset/request', {'email': EMAIL}).status, 200)
            self.app.mail_worker.wait_idle()
        self.assertEqual(len(threads), 1)
        self.assertIsNot(threads[0], caller)
        started = time.monotonic()
        self.assertEqual(self.browser().post('/api/auth/password-reset/request', {'email': EMAIL}).status, 200)
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(self.mail.sent, [])
        self.mail.gate.set()
        self.app.mail_worker.wait_idle()
        self.assertEqual(len(self.mail.sent), 1)

    def test_link_ignores_the_host_header(self):
        self.browser().register()
        self.ask(self.browser(), headers={'HTTP_HOST': 'localhost:8000', 'HTTP_X_FORWARDED_HOST': 'evil.example'})
        self.assertEqual(self.browser().post('/api/auth/password-reset/request', {'email': EMAIL},
                                             headers={'HTTP_HOST': 'evil.example'}).status, 400)
        self.assertEqual(len(self.mail.sent), 1)
        self.token()

    def test_limits_per_network(self):
        self.browser().register()
        for _ in range(5):
            self.assertEqual(self.ask(self.browser()).status, 200)
        limited = self.ask(self.browser())
        self.assertEqual((limited.status, limited.error), (429, 'rate_limit_exceeded'))
        self.assertEqual(len(self.mail.sent), 3)
        for _ in range(10):
            self.assertEqual(self.complete(self.browser(), 'x' * 43).status, 400)
        self.assertEqual(self.complete(self.browser(), 'x' * 43).status, 429)

    def test_bad_link_costs_no_hashing(self):
        self.browser().register()
        with mock.patch.object(type(FAST), 'hash', side_effect=AssertionError('hashed')), \
                mock.patch.object(self.app, '_scrypt_budget', side_effect=AssertionError('budget spent')):
            self.assertEqual(self.complete(self.browser(), 'x' * 43).error, 'invalid_reset_link')

    def test_a_good_link_is_checked_against_the_hashing_budget(self):
        self.browser().register()
        self.ask(self.browser())
        with mock.patch.object(self.app, '_scrypt_budget', return_value=self.app._format_error('rate_limit_exceeded', 429)):
            self.assertEqual(self.complete(self.browser(), self.token()).status, 429)
        self.assertEqual(self.complete(self.browser(), self.token()).status, 200)

    def test_input_and_csrf_checks(self):
        b = self.browser()
        ask, complete = '/api/auth/password-reset/request', '/api/auth/password-reset/complete'
        self.assertEqual(b.post(ask, {'email': 'nope'}).error, 'invalid_email')
        for path, body in ((ask, {}), (ask, {'email': 5}), (ask, {'email': EMAIL, 'x': '1'}), (ask, [EMAIL]),
                           (complete, {'token': 'x' * 43}), (complete, {'token': None, 'new_password': NEW})):
            self.assertEqual(b.post(path, body, remote_addr='10.1.1.1').error, 'invalid_input', body)
        for path, body in ((ask, {'email': EMAIL}), (complete, {'token': 'x' * 43, 'new_password': NEW})):
            self.assertEqual(b.post(path, body, headers={'HTTP_ORIGIN': 'https://evil.example'}).error, 'origin_mismatch')
            self.assertEqual(b.request('POST', path, body, headers={'HTTP_X_SETTLETABLE_ACTION': ''}).error,
                             'missing_action_header')
            self.assertEqual(b.get(path).status, 404)

    def test_off_without_a_mailer(self):
        app = self.make_app()
        self.assertIsNone(app.mailer)
        b = self.browser(app)
        self.assertNotIn('password_reset_enabled', b.get('/api/public-config').json)
        for name, body in (('request', {'email': EMAIL}), ('complete', {'token': 'x' * 43, 'new_password': NEW})):
            self.assertEqual(b.post(f'/api/auth/password-reset/{name}', body).status, 404)
        self.assertIsNone(app.mail_worker._thread)

    def test_off_with_accounts_off(self):
        app = self.make_app(account_config=None, mailer=self.mail)
        self.assertEqual(self.browser(app).post('/api/auth/password-reset/request', {'email': EMAIL}).status, 404)

    def test_email_failures(self):
        self.browser().register()
        with self.assertLogs('settletable.mailer', 'WARNING') as logs:
            self.mail.errors = [mailer.MailError('ConnectionResetError', temporary=True)]
            self.assertEqual(self.ask(self.browser()).status, 200)
            self.assertEqual(len(self.mail.sent), 1)  # sent on the second try
            self.mail.errors = [mailer.MailError('SMTPAuthenticationError 535', temporary=False)]
            self.assertEqual(self.ask(self.browser()).status, 200)
            self.assertEqual(self.mail.errors, [])  # not tried again
            self.assertEqual(len(self.mail.sent), 1)
            self.mail.errors = [RuntimeError(f'{EMAIL} secret')]
            self.ask(self.browser())
        self.assertNotIn(EMAIL, ' '.join(logs.output))
        self.assertNotIn('secret', ' '.join(logs.output))
        # The worker survived, the link still works, and a lost notice does not undo the reset.
        self.mail.errors = [mailer.MailError('SMTPDataError 550', temporary=False)]
        with self.assertLogs('settletable.mailer', 'WARNING'):
            self.assertEqual(self.complete(self.browser(), self.token()).status, 200)
        self.assertEqual(self.browser().login(password=NEW).status, 200)

    def test_locked_database_is_tried_again(self):
        self.browser().register()
        real, calls = Authority.begin_password_reset, []

        def busy_twice(authority, email):
            calls.append(1)
            if len(calls) < 3:
                raise AuthorityError('busy')
            return real(authority, email)
        with mock.patch.object(Authority, 'begin_password_reset', busy_twice):
            self.ask(self.browser())
        self.assertEqual(len(self.mail.sent), 1)

    def test_full_queue_answers_busy_for_everyone(self):
        with mock.patch.object(self.app.mail_worker, 'submit', return_value=False):
            for address in (EMAIL, 'nobody@example.com'):
                response = self.browser().post('/api/auth/password-reset/request', {'email': address})
                self.assertEqual((response.status, response.error), (503, 'busy'))

    def test_nothing_secret_in_the_request_log(self):
        self.browser().register()
        self.ask(self.browser())
        self.complete(self.browser(), self.token())
        for secret in (EMAIL, self.mail.sent[0][2], LINK_RE.search(self.mail.sent[0][2]).group(1), NEW):
            self.assertNotIn(secret, ' '.join(self.logs))


class MailConfigTests(unittest.TestCase):
    SITE = 'https://settle.example.com'

    def config(self, origin=SITE, **values):
        return mailer.MailConfig.from_env(origin, {f'SETTLETABLE_{k}': v for k, v in values.items()})

    def test_off_and_defaults(self):
        self.assertIsNone(self.config())
        self.assertIsNone(self.config(SMTP_PASSWORD='', SMTP_PORT='junk'))
        config = self.config(SMTP_PASSWORD=' re_secret ', SMTP_HOST='', MAIL_FROM='')
        self.assertEqual((config.host, config.port, config.username, config.password, config.sender),
                         ('smtp.resend.com', 465, 'resend', 're_secret', 'no-reply@settle.example.com'))
        self.assertNotIn('re_secret', repr(config))

    def test_bad_settings_stop_startup(self):
        for bad in ({'SMTP_PORT': '0'}, {'SMTP_PORT': '65536'}, {'SMTP_PORT': 'x'}, {'SMTP_HOST': 'a b'},
                    {'SMTP_HOST': '-x'}, {'SMTP_USERNAME': 'a b'}, {'MAIL_FROM': 'nope'},
                    {'MAIL_FROM': 'a@example.com\nBcc: b@example.com'}, {'MAIL_FROM': 'X <a@example.com>'}):
            with self.subTest(bad=bad), self.assertRaises(ValueError) as caught:
                self.config(SMTP_PASSWORD='re_secret', **bad)
            self.assertNotIn('re_secret', str(caught.exception))
        with self.assertRaises(ValueError):
            self.config(SMTP_PASSWORD='has space')
        with self.assertRaises(ValueError):
            self.config('http://settle.example.com', SMTP_PASSWORD='re_secret')

    def test_account_config(self):
        env = {'SETTLETABLE_SMTP_PASSWORD': 're_secret'}
        self.assertIsNone(accounts.AccountConfig.from_env(self.SITE, env))  # ignored while accounts are off
        config = accounts.AccountConfig.from_env(self.SITE, {**env, 'SETTLETABLE_ACCOUNTS_ENABLED': '1'})
        self.assertEqual(config.mail.host, 'smtp.resend.com')
        self.assertNotIn('re_secret', repr(config))


class SmtpMailerTests(unittest.TestCase):
    """The real ``SmtpMailer`` against stand-ins for ``smtplib``'s clients."""

    def client(self, **errors):
        client = mock.MagicMock()
        client.__enter__.return_value = client
        client.__exit__.return_value = False
        for name, error in errors.items():
            getattr(client, name).side_effect = error
        return client

    def send(self, client, port=465, to=EMAIL):
        config = mailer.MailConfig('smtp.example.com', port, 'resend', 're_secret', 'no-reply@settle.example.com')
        subject, text = mailer.reset_link_email('https://settle.example.com', 'T' * 43, 30)
        with mock.patch('smtplib.SMTP_SSL', return_value=client) as tls, \
                mock.patch('smtplib.SMTP', return_value=client) as plain:
            try:
                mailer.SmtpMailer(config).send(to, subject, text)
            finally:
                self.tls, self.plain = tls, plain

    def assertVerifies(self, context):
        self.assertTrue(context.check_hostname)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)

    def test_implicit_tls(self):
        client = self.client()
        self.send(client)
        self.plain.assert_not_called()
        self.assertVerifies(self.tls.call_args.kwargs['context'])
        self.assertEqual(self.tls.call_args.kwargs['local_hostname'], 'settle.example.com')
        client.login.assert_called_once_with('resend', 're_secret')
        message, sender, recipients = client.send_message.call_args.args
        self.assertEqual((sender, recipients), ('no-reply@settle.example.com', [EMAIL]))
        # What the receiver reads after the message has been through its wire format.
        read = email_package.message_from_bytes(message.as_bytes(), policy=email.policy.default)
        self.assertEqual(read['From'], 'SettleTable <no-reply@settle.example.com>')
        self.assertEqual(read['To'], EMAIL)
        self.assertEqual(read['Auto-Submitted'], 'auto-generated')
        self.assertIn('https://settle.example.com/#/reset-password?token=' + 'T' * 43 + '\n',
                      read.get_content().replace('\r\n', '\n'))

    def test_starttls_comes_before_the_password(self):
        client = self.client()
        self.send(client, port=587)
        self.tls.assert_not_called()
        names = [c[0] for c in client.method_calls]
        self.assertLess(names.index('starttls'), names.index('login'))
        self.assertVerifies(client.starttls.call_args.kwargs['context'])

    def test_no_password_without_tls(self):
        client = self.client(starttls=smtplib.SMTPNotSupportedError('no STARTTLS'))
        with self.assertRaises(mailer.MailError):
            self.send(client, port=587)
        client.login.assert_not_called()

    def test_errors_say_whether_to_try_again_and_nothing_else(self):
        for name, error, temporary in (
                ('login', smtplib.SMTPAuthenticationError(535, b'bad key re_secret'), False),
                ('send_message', smtplib.SMTPSenderRefused(451, b'later', 'x'), True),
                ('send_message', smtplib.SMTPDataError(550, b'domain not verified'), False),
                ('send_message', smtplib.SMTPRecipientsRefused({EMAIL: (550, b'no')}), False),
                ('login', smtplib.SMTPServerDisconnected('gone'), True),
                ('login', TimeoutError('slow'), True),
                ('login', ssl.SSLEOFError('closed early'), True),
                ('login', ssl.SSLCertVerificationError('bad certificate'), False)):
            with self.subTest(error=error), self.assertRaises(mailer.MailError) as caught:
                self.send(self.client(**{name: error}))
            self.assertIs(caught.exception.temporary, temporary)
            self.assertNotIn('re_secret', str(caught.exception))
            self.assertNotIn(EMAIL, str(caught.exception))


class SmtpConversationTests(unittest.TestCase):
    """The real ``smtplib`` client talking to a small server here. Only the TLS wrapping is left out."""

    def serve(self, *, rcpt=b'250 ok', data=b'250 queued', quit=b'221 bye'):
        listener = socket.create_server(('127.0.0.1', 0))
        self.addCleanup(listener.close)
        accepted = []

        def talk(connection):
            with connection, connection.makefile('rb') as lines:
                connection.sendall(b'220 hi\r\n')
                for line in lines:
                    verb = line.strip().upper()
                    reply = b'250 ok'
                    if verb.startswith(b'EHLO'):
                        reply = b'250-here\r\n250 AUTH PLAIN'
                    elif verb.startswith(b'AUTH'):
                        reply = b'235 ok'
                    elif verb.startswith(b'RCPT'):
                        reply = rcpt
                    elif verb == b'QUIT':
                        if quit is not None:  # None: just hang up
                            connection.sendall(quit + b'\r\n')
                        return
                    elif verb == b'DATA':
                        connection.sendall(b'354 go\r\n')
                        body = b''.join(iter(lines.readline, b'.\r\n'))
                        accepted.append(email_package.message_from_bytes(body, policy=email.policy.default))
                        reply = data
                    connection.sendall(reply + b'\r\n')

        def loop():
            while True:
                try:
                    connection, _ = listener.accept()
                except OSError:
                    return
                talk(connection)
        threading.Thread(target=loop, daemon=True).start()
        self.port = listener.getsockname()[1]
        return accepted

    def deliver(self, to=EMAIL):
        config = mailer.MailConfig('127.0.0.1', self.port, 'u', 'p', 'no-reply@settle.example.com')
        plain = lambda host, port, context=None, **options: smtplib.SMTP(host, port, **options)
        with mock.patch.object(mailer, 'IMPLICIT_TLS_PORTS', (self.port,)), mock.patch('smtplib.SMTP_SSL', plain):
            return mailer.MailWorker(retry_wait=0).send(mailer.SmtpMailer(config), to, 'Subject', 'Text')

    def test_sent_once_even_when_goodbye_fails(self):
        for reply in (b'221 bye', b'421 busy', b'451 x', b'500 x', None):
            with self.subTest(reply=reply):
                accepted = self.serve(quit=reply)
                with self.assertNoLogs('settletable.mailer', 'WARNING'):
                    self.assertTrue(self.deliver())
                self.assertEqual([m['To'] for m in accepted], [EMAIL])

    def test_which_refusals_are_tried_again(self):
        for refusal, tries in ((dict(rcpt=b'450 later'), 2), (dict(rcpt=b'550 no'), 1),
                               (dict(data=b'451 later'), 2), (dict(data=b'550 no'), 1)):
            with self.subTest(refusal=refusal), self.assertLogs('settletable.mailer', 'WARNING') as logs:
                self.serve(**refusal)
                self.assertFalse(self.deliver())
                self.assertEqual(len(logs.output), tries)
                self.assertNotIn(EMAIL, ' '.join(logs.output))

    def test_an_address_cannot_put_words_or_people_in_the_header(self):
        # Legal as an address, decoded by some Python versions (R9).
        forged = '=?utf-8?q?=22won_rm500=22_=3cvictim=40example.com=3e=2c?=@evil.example'
        self.assertEqual(identity.normalize_email(forged), forged)
        accepted = self.serve()
        with self.assertLogs('settletable.mailer', 'WARNING'):
            self.assertFalse(self.deliver(forged))
        self.assertEqual(accepted, [])
        for ordinary in ("o'brien+meals@example.com", 'a=b@example.com', 'who?me@example.com', '{x}|y@example.com'):
            self.assertTrue(self.deliver(identity.normalize_email(ordinary)), ordinary)
            self.assertEqual([a.addr_spec for a in accepted[-1]['To'].addresses], [ordinary])


class MailWorkerTests(unittest.TestCase):
    def test_second_try_waits(self):
        worker = mailer.MailWorker(retry_wait=0.3)
        times = []

        class Flaky:
            def send(self, *args):
                times.append(time.monotonic())
                raise mailer.MailError('ConnectionResetError', temporary=True)
        with self.assertLogs('settletable.mailer', 'WARNING'):
            self.assertFalse(worker.send(Flaky(), EMAIL, 's', 't'))
        self.assertEqual(len(times), 2)
        self.assertGreater(times[1] - times[0], 0.25)

    def test_a_closed_worker_refuses_jobs_and_finishes_accepted_ones(self):
        worker, done = mailer.MailWorker(retry_wait=0), []
        for number in range(5):
            self.assertTrue(worker.submit(lambda n=number: done.append(n)))
        worker.close()
        self.assertEqual(done, [0, 1, 2, 3, 4])
        self.assertFalse(worker.submit(lambda: done.append('late')))
        self.assertIsNone(worker._thread)

    def test_full_queue_and_close(self):
        worker = mailer.MailWorker(size=1, retry_wait=0)
        gate, started, done = threading.Event(), threading.Event(), []
        self.addCleanup(gate.set)

        def slow():
            started.set()
            gate.wait(timeout=10)
        self.assertTrue(worker.submit(slow))
        started.wait(timeout=10)
        self.assertTrue(worker.submit(lambda: done.append(1)))
        self.assertFalse(worker.submit(lambda: done.append(2)))
        gate.set()
        worker.wait_idle()
        self.assertEqual(done, [1])
        thread = worker._thread
        worker.close()
        self.assertFalse(thread.is_alive())
        worker.close()  # harmless twice


if __name__ == '__main__':
    unittest.main()
