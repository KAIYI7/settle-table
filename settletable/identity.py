"""Account identity primitives: normalization, password policy and hashing.

Pure helpers with no SQLite access. ``Authority`` owns persistence and decides
when these run (always outside a write transaction, because scrypt is slow).
Errors are raised as ``ValueError`` subclasses carrying a stable public code.
"""
from dataclasses import dataclass, field
import hashlib
import hmac
import re
import secrets
import threading
import unicodedata


class IdentityError(ValueError):
    """Safe public failure. Never includes passwords, tokens or emails."""
    def __init__(self, code):
        self.code = code
        super().__init__(code)


ACCOUNT_SESSION_DOMAIN = b'settletable-account-session-v1\0'
PASSWORD_RESET_DOMAIN = b'settletable-password-reset-v1\0'
LOGIN_THROTTLE_DOMAIN = b'settletable-login-throttle-v1\0'
PASSWORD_SCHEME = 'scrypt-v1'

PASSWORD_MIN_LENGTH = 12
PASSWORD_MAX_LENGTH = 128
EMAIL_MAX_LENGTH = 254

_TOKEN_RE = re.compile(r'[A-Za-z0-9_-]{43}')
_EMAIL_RE = re.compile(
    r'[A-Za-z0-9.!#$%&\'*+/=?^_`{|}~-]{1,64}'
    r'@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?'
    r'(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+')

# A short built-in screen for the most common choices at or above the minimum
# length. It is not a breach corpus; it only removes the most obvious guesses.
_COMMON_PASSWORDS = frozenset({
    '123456789012', '1234567890123', '12345678901234', '123456789123',
    '111111111111', '000000000000', '123123123123', '121212121212',
    'qwertyuiopas', 'qwertyuiop12', 'qwertyuiop123', 'qwerty123456',
    '1qaz2wsx3edc', '1q2w3e4r5t6y', 'zaq12wsxcde3', 'asdfghjkl123',
    'password1234', 'password12345', 'password123456', 'passwordpassword',
    'password123!', 'p@ssw0rd1234', 'p@ssword1234', 'passw0rd1234',
    'iloveyou1234', 'letmein12345', 'welcome12345', 'welcome123456',
    'abc123456789', 'abcdefghijkl', 'abcd12345678', 'aaaaaaaaaaaa',
    'football1234', 'baseball1234', 'superman1234', 'sunshine1234',
    'princess1234', 'starwars1234', 'monkey123456', 'dragon123456',
    'administrator', 'administrator1', 'changeme1234', 'trustno11234',
    'settletable1', 'settletable12', 'settletable123', 'settletable2026',
})


def normalize_email(value):
    """Trimmed, lowercased ASCII address, or ``invalid_email``."""
    if type(value) is not str or len(value) > EMAIL_MAX_LENGTH + 64:
        raise IdentityError('invalid_email')
    email = value.strip().lower()
    if (not email or len(email) > EMAIL_MAX_LENGTH or not email.isascii()
            or _EMAIL_RE.fullmatch(email) is None):
        raise IdentityError('invalid_email')
    local = email.split('@', 1)[0]
    if local.startswith('.') or local.endswith('.') or '..' in local:
        raise IdentityError('invalid_email')
    return email


def normalize_password(value):
    """NFKC-normalized password, or ``invalid_password`` for malformed input."""
    if type(value) is not str or len(value) > PASSWORD_MAX_LENGTH * 4:
        raise IdentityError('invalid_password')
    password = unicodedata.normalize('NFKC', value)
    if not password or len(password) > PASSWORD_MAX_LENGTH:
        raise IdentityError('invalid_password')
    if any(unicodedata.category(c) in ('Cc', 'Cs') for c in password):
        raise IdentityError('invalid_password')
    return password


def check_password_policy(password, email):
    """Enforce the sign-up/change policy on an already-normalized password."""
    if len(password) < PASSWORD_MIN_LENGTH:
        raise IdentityError('weak_password')
    folded = password.casefold()
    if folded in _COMMON_PASSWORDS or len(set(folded)) < 4:
        raise IdentityError('weak_password')
    if email is not None:
        local = email.split('@', 1)[0]
        if folded in (email, local) or (len(local) >= 4 and folded.startswith(local)
                                         and len(folded) - len(local) < 4):
            raise IdentityError('weak_password')


def new_account_token():
    return secrets.token_urlsafe(32)


def account_session_verifier(token):
    if type(token) is not str or _TOKEN_RE.fullmatch(token) is None:
        raise IdentityError('invalid_session')
    return hashlib.sha256(ACCOUNT_SESSION_DOMAIN + token.encode('ascii')).digest()


def password_reset_verifier(token):
    if type(token) is not str or _TOKEN_RE.fullmatch(token) is None:
        raise IdentityError('invalid_reset_link')
    return hashlib.sha256(PASSWORD_RESET_DOMAIN + token.encode('ascii')).digest()


def login_throttle_key(normalized_email):
    return hashlib.sha256(LOGIN_THROTTLE_DOMAIN + normalized_email.encode('ascii')).digest()


@dataclass(frozen=True, slots=True)
class PasswordHash:
    scheme: str
    n: int
    r: int
    p: int
    salt: bytes = field(repr=False)
    hash: bytes = field(repr=False)


_SCRYPT_MAX_BYTES = 1 << 30


def _scrypt_params_ok(n, r, p):
    return (type(n) is int and type(r) is int and type(p) is int
            and 2 <= n <= 2 ** 20 and n & (n - 1) == 0 and 1 <= r <= 32 and 1 <= p <= 16
            and 128 * r * (n + p) <= _SCRYPT_MAX_BYTES)


class ScryptHasher:
    """scrypt with OWASP-minimum defaults and a process-wide concurrency cap.

    Tests may pass cheaper parameters; production uses the defaults. Stored
    parameters always drive verification, so lowering the policy later never
    weakens checks against existing hashes.
    """
    _gate = threading.BoundedSemaphore(2)
    _dummies = {}
    _dummies_lock = threading.Lock()

    def __init__(self, *, n=2 ** 17, r=8, p=1, wait_seconds=10.0):
        if not _scrypt_params_ok(n, r, p):
            raise ValueError('scrypt parameters out of range')
        self.n, self.r, self.p = n, r, p
        self.wait_seconds = wait_seconds

    def _derive(self, password, salt, n, r, p):
        if not self._gate.acquire(timeout=self.wait_seconds):
            raise IdentityError('busy')
        try:
            return hashlib.scrypt(password.encode('utf-8'), salt=salt, n=n, r=r, p=p,
                                  maxmem=128 * r * (n + p) + (1 << 20), dklen=32)
        except (ValueError, TypeError, OverflowError, MemoryError):
            raise IdentityError('storage_error') from None
        finally:
            self._gate.release()

    def hash(self, password):
        salt = secrets.token_bytes(16)
        return PasswordHash(PASSWORD_SCHEME, self.n, self.r, self.p, salt,
                            self._derive(password, salt, self.n, self.r, self.p))

    def verify(self, password, stored):
        if (type(stored) is not PasswordHash or stored.scheme != PASSWORD_SCHEME
                or not _scrypt_params_ok(stored.n, stored.r, stored.p)
                or type(stored.salt) is not bytes or type(stored.hash) is not bytes
                or len(stored.hash) != 32):
            return False
        candidate = self._derive(password, stored.salt, stored.n, stored.r, stored.p)
        return hmac.compare_digest(candidate, stored.hash)

    def verify_dummy(self, password):
        """Spend the same work as a real check when no account matches."""
        key = (self.n, self.r, self.p)
        # Built lazily (so guest-only processes never pay for it), once per
        # process and parameter set.
        with ScryptHasher._dummies_lock:
            dummy = ScryptHasher._dummies.get(key)
            if dummy is None:
                dummy = ScryptHasher._dummies[key] = self.hash(secrets.token_urlsafe(16))
        self.verify(password, dummy)
        return False

    def needs_rehash(self, stored):
        if type(stored.n) is not int or type(stored.r) is not int or type(stored.p) is not int:
            return True
        return (stored.scheme != PASSWORD_SCHEME or stored.n < self.n
                or stored.r < self.r or stored.p < self.p)


# --- Device labels (.scratch/account-phase4/SPEC.md §5.1) -------------------
# A coarse, fixed-vocabulary summary of the User-Agent. The raw header is never
# stored; only one of these labels (or None) is.

_BROWSERS = (  # checked in order: Edge, Opera and Samsung also say "Chrome"
    ('Edge', ('Edg/', 'EdgA/', 'EdgiOS/')),
    ('Opera', ('OPR/', 'OPiOS/')),
    ('Samsung Internet', ('SamsungBrowser/',)),
    ('Firefox', ('Firefox/', 'FxiOS/')),
    ('Chrome', ('Chrome/', 'CriOS/')),
    ('Safari', ('Safari/',)),
)
_SYSTEMS = (  # iPad before macOS; Android before Linux
    ('iPadOS', ('iPad',)),
    ('iOS', ('iPhone', 'iPod')),
    ('Android', ('Android',)),
    ('ChromeOS', ('CrOS',)),
    ('Windows', ('Windows NT',)),
    ('macOS', ('Macintosh', 'Mac OS X')),
    ('Linux', ('Linux',)),
)
DEVICE_LABELS = frozenset(
    [f'{b} on {s}' for b, _ in _BROWSERS for s, _ in _SYSTEMS]
    + [b for b, _ in _BROWSERS] + [f'{s} device' for s, _ in _SYSTEMS])


def device_label(user_agent):
    """``"Chrome on Android"``-style label from a User-Agent, or None when unknown."""
    if type(user_agent) is not str or not user_agent:
        return None
    text = user_agent[:512]
    browser = next((name for name, marks in _BROWSERS if any(m in text for m in marks)), None)
    if browser == 'Safari' and 'Version/' not in text:
        browser = None  # other WebKit shells also say "Safari/"
    system = next((name for name, marks in _SYSTEMS if any(m in text for m in marks)), None)
    if browser and system:
        return f'{browser} on {system}'
    if browser:
        return browser
    if system:
        return f'{system} device'
    return None
