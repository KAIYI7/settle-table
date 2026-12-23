"""HTTP-facing account sign-in: configuration, cookies, per-IP limits and Google OIDC.

Spec: .scratch/account-auth-routes/SPEC.md. ``Authority`` owns every account
decision; this module only parses configuration, builds cookies, rate-limits by
client IP and performs the Google authorization-code exchange.
"""
import base64
from collections import OrderedDict, deque
from dataclasses import dataclass, field
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import re
import secrets
import ssl
import threading
import time
import unicodedata
from urllib.parse import urlencode, urlparse
import urllib.error
import urllib.request

from settletable.mailer import MailConfig

# __Host- cookies cannot be planted by a sibling subdomain (cookie tossing): the browser
# only accepts them from this exact origin with Secure, Path=/ and no Domain.
ACCOUNT_COOKIE = '__Host-settletable_account'
OAUTH_COOKIE = '__Host-settletable_oauth'
FROM_ENV = object()  # SettleTableApp default: read the account configuration from the environment
CALLBACK_PATH = '/api/auth/google/callback'
GOOGLE_AUTH_URL = 'https://accounts.google.com/o/oauth2/v2/auth'
GOOGLE_TOKEN_URL = 'https://oauth2.googleapis.com/token'
GOOGLE_ISSUERS = ('https://accounts.google.com', 'accounts.google.com')
OAUTH_COOKIE_TTL = 600
EXCHANGE_TIMEOUT = 10
MAX_TOKEN_RESPONSE = 65536
CLOCK_LEEWAY = 60
IAT_FUTURE_LIMIT = 300
CONFIG_ERROR = 'invalid account configuration'

# Fixed codes only: the callback never reflects provider text into a redirect.
REDIRECT_ERRORS = frozenset({
    'google_unavailable', 'google_cancelled', 'google_state_mismatch', 'google_exchange_failed',
    'google_token_invalid', 'rate_limited', 'signin_failed',
})

RATE_LIMITS = {
    'register': (5, 3600),
    'login': (20, 900),
    'password': (10, 900),
    'reset_request': (5, 3600),
    'reset_complete': (10, 900),
    'google_start': (20, 900),
    'google_callback': (30, 900),
    'associate': (30, 900),
    # Across all clients: bounds total scrypt work (about 0.6 s each) whatever the source.
    'scrypt_global': (60, 60),
}
GLOBAL_KEY = '*'

_CLIENT_ID_RE = re.compile(r'[0-9]{1,32}-[a-z0-9]{1,64}\.apps\.googleusercontent\.com')
_SECRET_RE = re.compile(r'[\x21-\x7e]{1,256}')
_B64_43 = re.compile(r'[A-Za-z0-9_-]{43}')
_B64_64 = re.compile(r'[A-Za-z0-9_-]{64}')
_SUBJECT_RE = re.compile(r'[\x21-\x7e]{1,255}')
_CODE_RE = re.compile(r'[\x21-\x7e]{1,2048}')
_LOOPBACK_HOSTS = ('localhost', '127.0.0.1')


class OidcError(Exception):
    """A Google sign-in failure carrying one of ``REDIRECT_ERRORS``."""
    def __init__(self, code):
        if code not in REDIRECT_ERRORS:
            raise ValueError('unknown sign-in error code')
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class GoogleConfig:
    client_id: str
    client_secret: str = field(repr=False)
    redirect_uri: str


@dataclass(frozen=True)
class AccountConfig:
    google: GoogleConfig | None = None
    mail: MailConfig | None = None  # password reset by email (SPEC password-reset)

    @classmethod
    def from_env(cls, server_origin, environ=None):
        """``None`` unless ``SETTLETABLE_ACCOUNTS_ENABLED=1`` (SPEC §2)."""
        env = os.environ if environ is None else environ
        enabled = env.get('SETTLETABLE_ACCOUNTS_ENABLED') or '0'
        if enabled not in ('0', '1'):
            raise ValueError(CONFIG_ERROR)
        if enabled == '0':
            # Google settings are ignored while accounts are off, so the owner can stage
            # the secret before enabling without breaking a production restart.
            return None
        mail = MailConfig.from_env(server_origin, env)
        client_id = env.get('SETTLETABLE_GOOGLE_CLIENT_ID') or None
        secret = env.get('SETTLETABLE_GOOGLE_CLIENT_SECRET') or None
        if client_id is None and secret is None:
            return cls(mail=mail)
        if client_id is None or secret is None:
            raise ValueError(CONFIG_ERROR)
        redirect_uri = env.get('SETTLETABLE_GOOGLE_REDIRECT_URI') or (str(server_origin).rstrip('/') + CALLBACK_PATH)
        return cls(google_config(client_id.strip(), secret.strip(), redirect_uri.strip()), mail)


def google_config(client_id, client_secret, redirect_uri):
    if (type(client_id) is not str or _CLIENT_ID_RE.fullmatch(client_id) is None
            or type(client_secret) is not str or _SECRET_RE.fullmatch(client_secret) is None
            or not _redirect_uri_ok(redirect_uri)):
        raise ValueError(CONFIG_ERROR)
    return GoogleConfig(client_id, client_secret, redirect_uri)


def _redirect_uri_ok(uri):
    if type(uri) is not str or len(uri) > 512:
        return False
    try:
        parsed = urlparse(uri)
        host = parsed.hostname
        parsed.port  # noqa: B018 - raises on a malformed port
    except ValueError:
        return False
    if parsed.scheme == 'http':
        secure_enough = host in _LOOPBACK_HOSTS
    else:
        secure_enough = parsed.scheme == 'https'
    return bool(secure_enough and host and not parsed.username and not parsed.password
                and not parsed.query and not parsed.fragment and not parsed.params
                and parsed.path == CALLBACK_PATH)


# --- Cookies (SPEC §3) ------------------------------------------------------

def account_cookie(token, max_age):
    # Strict: every account-authenticated call is a same-origin fetch, so no cross-site
    # navigation ever needs to carry it.
    return f'{ACCOUNT_COOKIE}={token}; HttpOnly; Secure; SameSite=Strict; Path=/; Max-Age={int(max_age)}'


def clear_account_cookie():
    return (f'{ACCOUNT_COOKIE}=; HttpOnly; Secure; SameSite=Strict; Path=/; Max-Age=0; '
            'Expires=Thu, 01 Jan 1970 00:00:00 GMT')


def oauth_cookie(value):
    # Lax: it must ride the top-level redirect back from Google to the callback.
    return f'{OAUTH_COOKIE}={value}; HttpOnly; Secure; SameSite=Lax; Path=/; Max-Age={OAUTH_COOKIE_TTL}'


def clear_oauth_cookie():
    return (f'{OAUTH_COOKIE}=; HttpOnly; Secure; SameSite=Lax; Path=/; Max-Age=0; '
            'Expires=Thu, 01 Jan 1970 00:00:00 GMT')


def single_cookie(cookie_header, name):
    """The value of ``name`` when the header carries it exactly once, else None.

    Two copies mean something other than this origin planted one; trust neither."""
    if not cookie_header:
        return None
    values = [part.split('=', 1)[1].strip() for part in cookie_header.split(';')
              if '=' in part and part.split('=', 1)[0].strip() == name]
    if len(values) != 1 or not values[0]:
        return None
    return values[0]


def limiter_key(client_ip):
    """IPv6 clients are grouped by /64, since one host typically controls a whole /64."""
    try:
        address = ipaddress.ip_address(client_ip)
    except ValueError:
        return str(client_ip)
    if address.version == 4:
        return str(address)
    if address.ipv4_mapped is not None:
        return str(address.ipv4_mapped)
    return str(ipaddress.ip_network(f'{address}/64', strict=False))


# --- Per-IP limits (SPEC §5) ------------------------------------------------

class RateLimiter:
    """In-process sliding windows keyed by (bucket, client IP), with a bounded key count."""

    def __init__(self, limits=None, *, clock=time.time, max_keys=10000):
        self._limits = dict(RATE_LIMITS if limits is None else limits)
        self._clock = clock
        self._max_keys = max_keys
        self._hits = OrderedDict()
        self._lock = threading.Lock()

    def hit(self, bucket, client_ip):
        """Record one attempt. Returns 0 when allowed, else the seconds to wait."""
        count, window = self._limits[bucket]
        now = self._clock()
        key = (bucket, client_ip)
        with self._lock:
            hits = self._hits.pop(key, None) or deque()
            while hits and hits[0] <= now - window:
                hits.popleft()
            if len(hits) >= count:
                self._hits[key] = hits
                return max(1, int(hits[0] + window - now + 0.999))
            hits.append(now)
            self._hits[key] = hits
            while len(self._hits) > self._max_keys:
                self._hits.popitem(last=False)
            return 0


# --- Google OIDC (SPEC §8) ---------------------------------------------------

def _b64url(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b'=').decode('ascii')


def pkce_challenge(verifier):
    return _b64url(hashlib.sha256(verifier.encode('ascii')).digest())


def _oauth_mac(key, body):
    return _b64url(hmac.new(key, b'settletable-oauth-v1\0' + body.encode('ascii'), hashlib.sha256).digest())


@dataclass(frozen=True)
class OAuthRequest:
    issued: int
    state: str
    nonce: str
    verifier: str = field(repr=False)

    def cookie_value(self, key):
        """Signed with the process key, so only requests this server started are accepted."""
        body = f'{self.issued}.{self.state}.{self.nonce}.{self.verifier}'
        return f'{body}.{_oauth_mac(key, body)}'

    @classmethod
    def new(cls, now):
        return cls(int(now), secrets.token_urlsafe(32), secrets.token_urlsafe(32), secrets.token_urlsafe(48))

    @classmethod
    def parse(cls, value, now, key):
        """The pending request from the cookie, or ``None`` if absent, forged, malformed or stale."""
        if type(value) is not str or len(value) > 260 or not value.isascii():
            return None
        parts = value.split('.')
        if len(parts) != 5 or not parts[0].isdigit() or len(parts[0]) > 12:
            return None
        if not hmac.compare_digest(parts[4].encode('ascii'), _oauth_mac(key, '.'.join(parts[:4])).encode('ascii')):
            return None
        issued = int(parts[0])
        if not (_B64_43.fullmatch(parts[1]) and _B64_43.fullmatch(parts[2]) and _B64_64.fullmatch(parts[3])):
            return None
        if not (now - OAUTH_COOKIE_TTL <= issued <= now + CLOCK_LEEWAY):
            return None
        return cls(issued, parts[1], parts[2], parts[3])


def _reject_duplicate_keys(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError('duplicate key')
        out[key] = value
    return out


def _strict_json(raw):
    return json.loads(raw.decode('utf-8'), object_pairs_hook=_reject_duplicate_keys)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _https_post(url, body, headers, timeout):
    """POST over TLS with certificate verification; never follows redirects."""
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPSHandler(context=ssl.create_default_context()), _NoRedirect())
    request = urllib.request.Request(url, data=body, headers=headers, method='POST')
    try:
        with opener.open(request, timeout=timeout) as response:
            return response.status, response.read(MAX_TOKEN_RESPONSE + 1)
    except urllib.error.HTTPError as error:
        try:
            return error.code, error.read(MAX_TOKEN_RESPONSE + 1)
        finally:
            error.close()
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError):
        raise OidcError('google_exchange_failed') from None


def display_name_from_claims(claims):
    """``name``, then the email local part, then a generic label (SPEC §8.5)."""
    for candidate in (claims.get('name'),
                      claims.get('email').split('@', 1)[0] if type(claims.get('email')) is str else None):
        if type(candidate) is not str:
            continue
        text = unicodedata.normalize('NFC', candidate)
        text = ''.join(' ' if unicodedata.category(c) in ('Cc', 'Cf', 'Cs', 'Zl', 'Zp') else c for c in text)
        text = ' '.join(text.split())[:80].strip()
        if text:
            return text
    return 'Google user'


class GoogleOidcClient:
    def __init__(self, config, *, clock=time.time, post=None):
        self.config = config
        self._clock = clock
        self._post = post or _https_post

    def authorization_url(self, oauth_request):
        query = urlencode({
            'client_id': self.config.client_id,
            'redirect_uri': self.config.redirect_uri,
            'response_type': 'code',
            'scope': 'openid email profile',
            'state': oauth_request.state,
            'nonce': oauth_request.nonce,
            'code_challenge': pkce_challenge(oauth_request.verifier),
            'code_challenge_method': 'S256',
            'prompt': 'select_account',
        })
        return f'{GOOGLE_AUTH_URL}?{query}'

    def exchange(self, code, oauth_request):
        """Exchange the code and return validated ID-token claims (SPEC §8.3–§8.4)."""
        if type(code) is not str or _CODE_RE.fullmatch(code) is None:
            raise OidcError('google_exchange_failed')
        body = urlencode({
            'client_id': self.config.client_id,
            'client_secret': self.config.client_secret,
            'code': code,
            'code_verifier': oauth_request.verifier,
            'redirect_uri': self.config.redirect_uri,
            'grant_type': 'authorization_code',
        }).encode('ascii')
        status, raw = self._post(GOOGLE_TOKEN_URL, body, {
            'Content-Type': 'application/x-www-form-urlencoded',
            'Accept': 'application/json',
        }, EXCHANGE_TIMEOUT)
        if status != 200 or type(raw) is not bytes or len(raw) > MAX_TOKEN_RESPONSE:
            raise OidcError('google_exchange_failed')
        try:
            payload = _strict_json(raw)
        except (ValueError, UnicodeDecodeError, RecursionError):
            raise OidcError('google_exchange_failed') from None
        if type(payload) is not dict or type(payload.get('id_token')) is not str:
            raise OidcError('google_exchange_failed')
        return self.validate_id_token(payload['id_token'], oauth_request.nonce)

    def validate_id_token(self, id_token, expected_nonce):
        # Received directly from Google's token endpoint over verified TLS, so TLS
        # stands in for the signature check (OIDC Core 1.0 §3.1.3.7, item 6).
        claims = _decode_jwt_payload(id_token)
        client_id = self.config.client_id
        now = self._clock()
        aud = claims.get('aud')
        azp = claims.get('azp')
        if type(aud) is list:
            aud_ok = (all(type(a) is str for a in aud) and client_id in aud and azp == client_id)
        else:
            aud_ok = aud == client_id
        exp, iat = claims.get('exp'), claims.get('iat')
        nonce = claims.get('nonce')
        checks = (
            claims.get('iss') in GOOGLE_ISSUERS,
            aud_ok,
            azp is None or azp == client_id,
            type(exp) is int and now <= exp + CLOCK_LEEWAY,
            type(iat) is int and iat <= now + IAT_FUTURE_LIMIT,
            type(nonce) is str and nonce.isascii()
            and hmac.compare_digest(nonce.encode('ascii'), expected_nonce.encode('ascii')),
            type(claims.get('sub')) is str and _SUBJECT_RE.fullmatch(claims['sub']) is not None,
        )
        if not all(checks):
            raise OidcError('google_token_invalid')
        email = claims.get('email')
        return {
            'sub': claims['sub'],
            'email': email if type(email) is str else None,
            # Only the JSON boolean true counts; a string "true" does not.
            'email_verified': claims.get('email_verified') is True,
            'name': display_name_from_claims(claims),
        }


def _decode_jwt_payload(token):
    if type(token) is not str or len(token) > 16384:
        raise OidcError('google_token_invalid')
    parts = token.split('.')
    if len(parts) != 3 or not all(re.fullmatch(r'[A-Za-z0-9_-]*', p) for p in parts) or not parts[1]:
        raise OidcError('google_token_invalid')
    try:
        raw = base64.urlsafe_b64decode(parts[1] + '=' * (-len(parts[1]) % 4))
        claims = _strict_json(raw)
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise OidcError('google_token_invalid') from None
    if type(claims) is not dict:
        raise OidcError('google_token_invalid')
    return claims
