"""Shared harness for the account route tests (SPEC account-auth-routes).

Not a test module itself: a cookie-jar browser over the WSGI app, a settable clock
and a fake Google token endpoint.
"""
import base64
from io import BytesIO
import json
from pathlib import Path
import tempfile
import unittest
from urllib.parse import parse_qs, urlparse

from settletable import accounts
from settletable.authority import AccountCredential
from settletable.identity import ScryptHasher
from settletable.public_creation import PublicCreationConfig, PublicCreationGate
from settletable.transport import SettleTableApp

FAST = ScryptHasher(n=2 ** 8, r=8, p=1)
PASSWORD = 'correct horse battery'
CLIENT_ID = '123456789012-abcdefghij0123456789.apps.googleusercontent.com'
CLIENT_SECRET = 'GOCSPX-route-test-secret-0001'
ORIGIN = 'http://localhost:8000'
REDIRECT_URI = ORIGIN + accounts.CALLBACK_PATH
START = 1_800_000_000.0
LOCAL_TESTS = Path(__file__).resolve().parent.parent / '.local' / 'tests'


class Clock:
    def __init__(self, now=START):
        self.now = now

    def __call__(self):
        return self.now


def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode('ascii')


def id_token(claims, raw_payload=None):
    payload = raw_payload if raw_payload is not None else json.dumps(claims).encode('utf-8')
    header = b64(json.dumps({'alg': 'RS256', 'kid': 'k'}).encode('utf-8'))
    return f'{header}.{b64(payload)}.{b64(b"signature")}'


class FakeGoogle:
    """Stands in for Google's token endpoint; records every exchange."""

    def __init__(self, clock):
        self.clock = clock
        self.calls = []
        self.status = 200
        self.raw = None
        self.raise_error = False
        self.claims = None
        self.nonce = None

    def good_claims(self, **overrides):
        claims = {
            'iss': 'https://accounts.google.com', 'aud': CLIENT_ID, 'azp': CLIENT_ID,
            'sub': '109876543210', 'email': 'gwen@example.com', 'email_verified': True,
            'name': 'Gwen Google', 'iat': int(self.clock()), 'exp': int(self.clock()) + 3600,
            'nonce': self.nonce,
        }
        claims.update(overrides)
        return {k: v for k, v in claims.items() if v is not ...}

    def __call__(self, url, body, headers, timeout):
        self.calls.append({'url': url, 'form': {k: v[0] for k, v in parse_qs(body.decode('ascii')).items()},
                           'headers': headers, 'timeout': timeout})
        if self.raise_error:
            raise accounts.OidcError('google_exchange_failed')
        if self.raw is not None:
            return self.status, self.raw
        claims = self.claims if self.claims is not None else self.good_claims()
        return self.status, json.dumps({'id_token': id_token(claims), 'access_token': 'ya29.x',
                                        'token_type': 'Bearer', 'expires_in': 3599}).encode('utf-8')


class Response:
    def __init__(self, status, headers, body):
        self.status = status
        self.header_list = headers
        self.headers = {}
        for k, v in headers:
            self.headers.setdefault(k, v)
        self.body = body
        try:
            self.json = json.loads(body.decode('utf-8'))
        except Exception:
            self.json = None
        self.set_cookies = {}
        for k, v in headers:
            if k == 'Set-Cookie':
                self.set_cookies[v.split('=', 1)[0]] = v

    @property
    def error(self):
        return (self.json or {}).get('error')

    @property
    def location(self):
        return self.headers.get('Location')


class Browser:
    """A cookie jar that replays Set-Cookie headers like a browser would."""

    def __init__(self, app, remote_addr='127.0.0.1'):
        self.app = app
        self.jar = {}
        self.remote_addr = remote_addr

    def request(self, method, path, body=None, headers=None, cookies=None, remote_addr=None):
        hdrs = dict(headers or {})
        path_part, _, query = path.partition('?')
        environ = {
            'REQUEST_METHOD': method, 'PATH_INFO': path_part, 'QUERY_STRING': query,
            'REMOTE_ADDR': remote_addr or self.remote_addr, 'HTTP_HOST': 'localhost:8000',
            'wsgi.input': BytesIO(b''), 'wsgi.url_scheme': 'http',
        }
        jar = dict(self.jar)
        if cookies is not None:
            jar.update(cookies)
        jar = {k: v for k, v in jar.items() if v is not None}
        if jar:
            environ['HTTP_COOKIE'] = '; '.join(f'{k}={v}' for k, v in jar.items())
        if method in ('POST', 'DELETE'):
            if 'HTTP_ORIGIN' not in hdrs and 'HTTP_REFERER' not in hdrs and 'HTTP_AUTHORIZATION' not in hdrs:
                hdrs['HTTP_ORIGIN'] = ORIGIN
            hdrs.setdefault('HTTP_X_SETTLETABLE_ACTION', '1')
        if method == 'POST':
            raw = json.dumps({} if body is None else body).encode('utf-8') if not isinstance(body, bytes) else body
            environ['wsgi.input'] = BytesIO(raw)
            environ['CONTENT_LENGTH'] = str(len(raw))
        environ.update(hdrs)
        captured = {}

        def start_response(status, response_headers):
            captured['status'] = int(status.split()[0])
            captured['headers'] = list(response_headers)

        body_out = b''.join(self.app(environ, start_response))
        response = Response(captured['status'], captured['headers'], body_out)
        for name, header in response.set_cookies.items():
            value = header.split(';', 1)[0].split('=', 1)[1]
            if 'Max-Age=0' in header or not value:
                self.jar.pop(name, None)
            else:
                self.jar[name] = value
        return response

    def get(self, path, **kw):
        return self.request('GET', path, **kw)

    def post(self, path, body=None, **kw):
        return self.request('POST', path, body, **kw)

    # --- flows -----------------------------------------------------------
    def register(self, email='alice@example.com', password=PASSWORD, name='Alice'):
        return self.post('/api/auth/register', {'email': email, 'password': password, 'display_name': name})

    def login(self, email='alice@example.com', password=PASSWORD):
        return self.post('/api/auth/login', {'email': email, 'password': password})

    def google_start(self):
        return self.get('/api/auth/google/start')

    @property
    def account(self):
        return self.jar.get(accounts.ACCOUNT_COOKIE)

    @property
    def guest(self):
        return self.jar.get('settletable_session')


class AccountRouteCase(unittest.TestCase):
    """An accounts-enabled app with Google configured against a fake token endpoint."""

    google = True

    def setUp(self):
        LOCAL_TESTS.mkdir(parents=True, exist_ok=True)
        self._tmp = tempfile.TemporaryDirectory(dir=LOCAL_TESTS, ignore_cleanup_errors=True)
        self.db_path = Path(self._tmp.name) / 'routes.sqlite'
        self.clock = Clock()
        self.fake_google = FakeGoogle(self.clock)
        self.logs = []
        self.app = self.make_app()

    def make_app(self, *, account_config='default', public_gate=None, mailer=None):
        if account_config == 'default':
            google = (accounts.google_config(CLIENT_ID, CLIENT_SECRET, REDIRECT_URI) if self.google else None)
            account_config = accounts.AccountConfig(google)
        google_client = None
        if account_config is not None and account_config.google is not None:
            google_client = accounts.GoogleOidcClient(account_config.google, clock=self.clock, post=self.fake_google)
        app = SettleTableApp(self.db_path, clock=self.clock, logger=self.logs.append,
                             account_config=account_config, google_client=google_client,
                             password_hasher=FAST, public_creation_gate=public_gate, mailer=mailer)
        self.addCleanup(app.close)
        return app

    def tearDown(self):
        self.app.close()
        self._tmp.cleanup()

    def browser(self, app=None, remote_addr='127.0.0.1'):
        return Browser(app or self.app, remote_addr)

    # --- meal helpers ------------------------------------------------------
    def bootstrap(self, browser, meal_id='m1', diners=('D1', 'D2')):
        participants = [{'id': 'O', 'name': 'Olivia', 'organizer': True}]
        participants += [{'id': d, 'name': f'Diner {d}', 'organizer': False} for d in diners]
        response = browser.post(f'/api/meals/{meal_id}/bootstrap', {'participants': participants})
        self.assertEqual(response.status, 201, response.json)
        return response

    def invite(self, organizer, participant_id, meal_id='m1'):
        response = organizer.post(f'/api/meals/{meal_id}/invitations',
                                  {'participant_id': participant_id, 'invite_ttl': 3600})
        self.assertEqual(response.status, 201, response.json)
        return response.json['token']

    def redeem(self, browser, token, meal_id='m1'):
        return browser.post(f'/api/meals/{meal_id}/invitations/redeem', {'invitation_token': token})

    def link_keeping_guest(self, browser, meal_id='m1'):
        """Link the browser's guest seat to its account while keeping the guest cookie.

        The HTTP routes never leave both (SPEC account-login-ui §7); this builds the
        agreeing-cookies state directly so resolution rules stay covered."""
        self.app.get_authority().bind_meal_membership(AccountCredential(browser.account), browser.guest, meal_id)

    def snapshot(self, browser, meal_id='m1', **kw):
        return browser.get(f'/api/meals/{meal_id}/snapshot', **kw)

    def google_sign_in(self, browser, **claim_overrides):
        start = browser.google_start()
        self.assertEqual(start.status, 302)
        query = parse_qs(urlparse(start.location).query)
        self.fake_google.nonce = query['nonce'][0]
        self.fake_google.claims = self.fake_google.good_claims(**claim_overrides) if claim_overrides else None
        return browser.get(f"{accounts.CALLBACK_PATH}?state={query['state'][0]}&code=4/0AbCdEf-code&scope=openid")


def public_gate(clock):
    config = PublicCreationConfig(
        enabled=True, turnstile_secret_key=None, turnstile_sitekey='test-sitekey',
        turnstile_expected_action='public_create_meal', turnstile_expected_hostname='localhost',
        max_total_meals=50, max_meals_per_day=50, max_public_diners=10,
        rate_limit_burst=10, rate_limit_hourly=10, rate_limit_daily=10,
        burst_window_seconds=120.0, hourly_window_seconds=3600.0, daily_window_seconds=86400.0)
    return PublicCreationGate(config, clock=clock)
