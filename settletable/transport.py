"""Bounded same-origin transport adapter for SettleTable Authority.

Implements a defense-in-depth HTTP interface with strict wire boundary limits,
CSRF mitigation, host-only secure cookies, and unauthenticated landing separation.
"""
import base64
from dataclasses import asdict, is_dataclass
from fractions import Fraction
import hashlib
import hmac
import http.cookies
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import threading
import time
import unicodedata
from urllib.parse import urlparse, parse_qs

from settletable.authority import (
    PASSWORD_RESET_TTL,
    Authority, AuthorityError, Participant,
    ReplaceReceipt, SetOwnQuantity, AssignParticipantQuantity, SetItemAllocations, AllocationSpec, ReviewReceipt, Finalize,
    RevokeInvitation, RevokeSession, RevokeMembership,
    RecordContribution, ReverseContribution,
    RecordTransfer, ReverseTransfer,
    ReportContribution, ConfirmContribution, DeclineContribution, CancelContribution,
    ReportTransfer, ConfirmTransfer, DeclineTransfer, CancelTransfer,
    Receipt, ReceiptItem, ReceiptAdjustment, AccountCredential, diner_key,
)
from settletable import accounts
from settletable import identity
from settletable import payment_checkout
from settletable import payment_events
from settletable.identity import ScryptHasher
from settletable.mailer import MailWorker, SmtpMailer, password_changed_email, reset_link_email
from settletable.public_creation import PublicCreationConfig, PublicCreationGate, extract_client_ip

# Status code mappings per Section 5 of SPEC.md
STATUS_MAP = {
    # 400 Bad Request
    'invalid_input': 400,
    'invalid_join_target': 400,
    'participant_inactive': 400,
    'join_request_expired': 400,
    'invalid_join_request': 400,
    'invalid_token': 400,
    'malformed_json': 400,
    'duplicate_key': 400,
    'invalid_number': 400,
    'missing_action_header': 400,
    'conflicting_credentials': 400,
    'malformed_request': 400,
    'invalid_host': 400,
    'invalid_command_kind': 400,
    'missing_receipt': 400,
    'missing_amount': 400,
    'subtotal_mismatch': 400,
    'receipt_total_mismatch': 400,
    'discount_over_base': 400,
    'zero_base': 400,
    'pending_claim': 400,
    'incomplete_quantity': 400,
    'quantity_capacity': 400,
    'claim_missing': 400,
    'unknown_item': 400,
    'review_required': 400,
    'calculation_rejected': 400,
    'unsupported_command': 400,
    'invalid_invitation': 400,
    'invalid_organizer_claim': 400,
    'missing_turnstile_token': 400,
    'invalid_turnstile_token': 400,
    'turnstile_verification_failed': 400,
    'turnstile_token_reused': 400,
    'turnstile_action_mismatch': 400,
    'turnstile_hostname_mismatch': 400,
    'organizer_claim_expired': 410,
    'organizer_claim_consumed': 409,
    'organizer_claim_revoked': 409,
    'organizer_not_found': 404,
    'invalid_image': 400,
    'payment_details_empty': 400,
    'seat_changed': 409,
    'amount_exceeds_unfunded': 400,
    'amount_exceeds_debt': 400,
    'amount_exceeds_credit': 400,
    'invalid_email': 400,
    'invalid_password': 400,
    'weak_password': 400,
    'invalid_reset_link': 400,
    # 401 Unauthorized
    'invalid_session': 401,
    'invalid_credentials': 401,
    # Account sign-in conflicts and throttling
    'account_exists': 409,
    'membership_conflict': 409,
    'no_password': 409,
    'login_throttled': 429,
    # 403 Forbidden
    'forbidden': 403,
    'origin_mismatch': 403,
    'organizer_join_prohibited': 403,
    'not_the_payer': 403,
    'not_the_recipient': 403,
    'not_the_sender': 403,
    'cannot_confirm_own_payment': 403,
    # 404 Not Found
    'participant_not_found': 404,
    'join_request_not_found': 404,
    'meal_not_found': 404,
    'photo_not_found': 404,
    'payment_details_not_found': 404,
    'transfer_screenshot_not_found': 404,
    'report_not_found': 404,
    # 409 Conflict
    'ambiguous_participant_name': 409,
    'join_request_conflict': 409,
    'active_join_request_exists': 409,
    'command_conflict': 409,
    'revision_conflict': 409,
    'financial_revision_conflict': 409,
    'item_revision_conflict': 409,
    'receipt_digest_conflict': 409,
    'active_invitation_exists': 409,
    'already_revoked': 409,
    'finalized': 409,
    'meal_not_finalized': 409,
    'not_finalized': 409,
    'invalid_finalization_basis': 409,
    'overpayment_prohibited': 400,
    'invalid_contribution_status': 409,
    'contribution_not_found': 404,
    'self_transfer_prohibited': 400,
    'not_a_debtor': 400,
    'not_a_creditor': 400,
    'over_settlement_prohibited': 400,
    'transfer_not_found': 404,
    'invalid_transfer_status': 409,
    'invalid_report_status': 409,
    'report_conflict': 409,
    'possible_double_count': 409,
    'active_peer_transfers_exist': 409,
    'invalid_participant': 400,
    'simulation_conflict': 409,
    'event_conflict': 409,
    'invalid_signature': 401,
    'invalid_event': 400,
    'checkout_demo_conflict': 409,
    'checkout_demo_stale': 409,
    'checkout_demo_active': 409,
    'checkout_demo_already_confirmed': 409,
    'checkout_demo_amount_changed': 409,
    'checkout_demo_no_free_amount': 409,
    'payment_watch_conflict': 409,
    'payment_watch_not_available': 409,
    'export_in_progress': 409,
    'claimed_item_deletion': 409,
    'retired_source': 409,
    'source_kind_conflict': 409,
    'meal_exists': 409,
    'creation_in_progress': 409,
    # 411 Length Required
    'missing_content_length': 411,
    # 413 Payload Too Large
    'payload_too_large': 413,
    # 429 Too Many Requests
    'resource_limit': 429,
    'notion_rate_limited': 429,
    'rate_limit_exceeded': 429,
    'daily_capacity_exceeded': 429,
    # 431 Request Header Fields Too Large
    'header_too_large': 431,
    # 500 Internal Server Error
    'storage_error': 500,
    'photo_corrupted': 500,
    'internal_error': 500,
    # 502 Bad Gateway
    'notion_error': 502,
    # 503 Service Unavailable
    'commit_uncertain': 503,
    'busy': 503,
    'ocr_unavailable': 503,
    'simulation_disabled': 503,
    'checkout_disabled': 503,
    'checkout_retry': 503,
    'checkout_unavailable': 503,
    'checkout_demo_disabled': 503,
    'payment_watch_disabled': 503,
    'public_creation_disabled': 503,
    'notion_auth_error': 400,
    # 507 Insufficient Storage
    'capacity_exceeded': 507,
}

MAX_BODY_BYTES = 1_048_576  # 1 MB
MAX_IMAGE_BYTES = 5_242_880  # 5 MB
MAX_HEADER_LINE_BYTES = 4_096  # 4 KB
MAX_TOTAL_HEADERS_BYTES = 16_384  # 16 KB
MAX_JSON_DEPTH = 10
MAX_INT_DIGITS = 19
TOKEN_REDACT_REGEX = re.compile(r'(/api/(?:meals/[^/]+/)?(?:invitations|organizer-claims)/)[A-Za-z0-9_-]{43}')
# Authenticated meal routes on which an account cookie is resolved against the guest
# credential (SPEC account-auth-routes §6). session/rotate stays guest-only, and the
# unauthenticated redeem/claim/inspect routes never resolve. POST join-requests (create)
# is excluded at the call site.
_ACCOUNT_RESOLVED_MEAL_ROUTE = re.compile(
    r'/api/meals/([^/]+)/(snapshot|participants/[^/]+/payment-(?:simulation|checkout)|checkout-demo|payment-watch|organizer-claims'
    r'|invitations|join-requests|join-requests/[^/]+/review|apply|ocr/extract|receipt/photo'
    r'|receipt/photo/share|export/notion|export/notion/public-url|payment-details/[^/]+(?:/qr)?'
    r'|transfer-screenshots/[^/]+)')
_CLEAR_GUEST_COOKIE = ('settletable_session=; HttpOnly; Secure; SameSite=Strict; Path=/; Max-Age=0; '
                       'Expires=Thu, 01 Jan 1970 00:00:00 GMT')
_ASSOCIATE_ROUTE = re.compile(r'/api/meals/([A-Za-z0-9_-]+)/associate-account')
STATIC_DIR = Path(__file__).parent / 'static'
STATIC_FILES = {
    'style.css': 'text/css; charset=utf-8',
    'app.js': 'application/javascript; charset=utf-8',
    'logo.png': 'image/png',
    'icon-512.png': 'image/png',
}
# Public pages that search engines and Google's app check may probe with HEAD.
PUBLIC_PAGES = {'/': 'index.html', '/privacy': 'privacy.html', '/terms': 'terms.html'}
# Cache busting: index.html references these assets as /static/<name>?v=<content hash>.
# Cloudflare rewrites the origin's `no-cache` on /static/* to a 4-hour browser cache,
# so a new URL per content change is what makes a deploy reach returning browsers.
_ASSET_REF_RE = re.compile(rb'(["\'])/static/(style\.css|app\.js|logo\.png|icon-512\.png)\1')
_IMMUTABLE_CACHE = 'public, max-age=31536000, immutable'
_asset_version_cache = {}


def content_version(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()[:16]


def static_asset_version(filename):
    """Content hash of a ``STATIC_FILES`` entry, cached per (mtime_ns, size)."""
    fpath = STATIC_DIR / filename
    st = fpath.stat()
    key = (st.st_mtime_ns, st.st_size)
    cached = _asset_version_cache.get(filename)
    if cached is not None and cached[0] == key:
        return cached[1]
    version = content_version(fpath.read_bytes())
    _asset_version_cache[filename] = (key, version)
    return version


def versioned_html(raw: bytes) -> bytes:
    """Append ``?v=<content hash>`` to a page's own asset references."""
    def repl(m):
        name = m.group(2).decode('ascii')
        try:
            version = static_asset_version(name)
        except OSError:
            return m.group(0)
        quote = m.group(1)
        return quote + f'/static/{name}?v={version}'.encode('ascii') + quote
    return _ASSET_REF_RE.sub(repl, raw)


def redact_log_string(s: str) -> str:
    # 1. Redact API token paths (invitations and organizer claims)
    s = re.sub(r'(/api/(?:meals/[^/]+/)?invitations/)[A-Za-z0-9_-]{43}(/redeem)?', r'\1[REDACTED]\2', s)
    s = re.sub(r'(/api/organizer-claims/)[A-Za-z0-9_-]{43}', r'\1[REDACTED]', s)
    s = re.sub(r'(/api/meals/[^/]+/organizer-claims/)[A-Za-z0-9_-]{43}(/claim)?', r'\1[REDACTED]\2', s)
    # 2. Redact HTML landing routes with tokens
    s = re.sub(r'(/(?:claim-organizer|claim|invite)/)[A-Za-z0-9_-]{43}', r'\1[REDACTED]', s)
    # 3. HTTP Authorization headers
    s = re.sub(r'(Bearer\s+)[A-Za-z0-9_-]+', r'\1[REDACTED]', s, flags=re.IGNORECASE)
    # 4. Cookies
    s = re.sub(r'((?:settletable_session|settletable_account|settletable_oauth)=)[A-Za-z0-9_.-]+', r'\1[REDACTED]', s)
    # 5. Notion and integration tokens
    s = re.sub(r'(secret_|ntn_)[A-Za-z0-9_-]{10,}', r'\1[REDACTED]', s)
    # 6. Query strings: token, claim_token, cred, credential, and the OAuth callback's code and state
    s = re.sub(r'((?:^|[?&])(?:token|claim_token|invitation_token|cred|credential|code|state)=)[^&#\s]+', r'\1[REDACTED]', s, flags=re.IGNORECASE)
    # 7. JSON fields in logged request/response payloads or diagnostic messages
    s = re.sub(r'"(?:token|claim_token|invitation_token|cred|credential|organizer_credential|settletable_session|settletable_account|password|current_password|new_password)"\s*:\s*"[^"]+"', r'"token":"[REDACTED]"', s)
    return s


class TransportError(Exception):
    def __init__(self, code, status=None):
        super().__init__(code)
        self.code = code
        self.status = status or STATUS_MAP.get(code, 400)


def _reject_duplicates(pairs):
    seen = set()
    result = {}
    for key, val in pairs:
        norm_key = unicodedata.normalize('NFC', key)
        if norm_key in seen:
            raise TransportError('duplicate_key', 400)
        seen.add(norm_key)
        result[key] = val
    return result


def _reject_float(val):
    raise TransportError('invalid_number', 400)


def _reject_constant(val):
    raise TransportError('invalid_number', 400)


def _check_nesting_depth(s):
    depth = 0
    max_d = 0
    in_str = False
    esc = False
    for char in s:
        if in_str:
            if esc:
                esc = False
            elif char == '\\':
                esc = True
            elif char == '"':
                in_str = False
        else:
            if char == '"':
                in_str = True
            elif char in ('{', '['):
                depth += 1
                if depth > max_d:
                    max_d = depth
            elif char in ('}', ']'):
                depth -= 1
    return max_d


def parse_strict_json(body_bytes):
    if len(body_bytes) > MAX_BODY_BYTES:
        raise TransportError('payload_too_large', 413)
    try:
        text = body_bytes.decode('utf-8')
    except UnicodeDecodeError:
        raise TransportError('malformed_json', 400) from None

    if _check_nesting_depth(text) > MAX_JSON_DEPTH:
        raise TransportError('malformed_json', 400)

    try:
        data = json.loads(
            text,
            object_pairs_hook=_reject_duplicates,
            parse_float=_reject_float,
            parse_constant=_reject_constant,
        )
    except TransportError:
        raise
    except Exception:
        raise TransportError('malformed_json', 400) from None

    # Validate integer sizes to prevent quadratic CPU attacks
    _validate_int_bounds(data)
    return data


def _validate_int_bounds(val):
    if isinstance(val, int) and not isinstance(val, bool):
        if len(str(abs(val))) > MAX_INT_DIGITS:
            raise TransportError('invalid_number', 400)
    elif isinstance(val, dict):
        for v in val.values():
            _validate_int_bounds(v)
    elif isinstance(val, list):
        for item in val:
            _validate_int_bounds(item)


def json_serializer(obj):
    if isinstance(obj, Fraction):
        return [obj.numerator, obj.denominator]
    if is_dataclass(obj):
        return asdict(obj)
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


def serialize_json(data):
    return json.dumps(data, default=json_serializer, separators=(',', ':')).encode('utf-8')


class SettleTableApp:
    def __init__(self, db_path, allowed_hosts=('localhost:8000', '127.0.0.1:8000', 'testserver'),
                 server_origin='http://localhost:8000', clock=None, logger=None, ocr_engine=None,
                 notion_client=None, allow_sync_export=False, simulation_config=None, simulation_client=None,
                 webhook_config=None, checkout_demo_config=None, checkout_demo_client=None, payment_watch_client=None,
                 storage_dir=None, session_ttl=None, public_creation_config=None, public_creation_gate=None,
                 account_config=accounts.FROM_ENV, google_client=None, password_hasher=None, account_limiter=None,
                 mailer=None, payment_checkout_origin=None):
        self.db_path = str(db_path)
        self.storage_dir = Path(storage_dir) if storage_dir is not None else None
        self.allowed_hosts = set(allowed_hosts)
        self.server_origin = server_origin.rstrip('/')
        self.clock = clock if clock is not None else time.time
        self.logger = logger
        self.ocr_engine = ocr_engine
        self.notion_client = notion_client
        self.session_ttl = session_ttl
        from settletable.payment_simulation import SimulationConfig, KaiPayClient
        self.simulation_config = simulation_config if simulation_config is not None else SimulationConfig.from_env()
        # "Pay with KaiPay": off unless configured, and only with the simulation on.
        self.payment_checkout_origin = (payment_checkout.checkout_origin(payment_checkout_origin)
                                        or payment_checkout.checkout_origin_from_env())
        if self.payment_checkout_origin is not None and self.simulation_config is None:
            raise ValueError('invalid_checkout_configuration')
        self.payment_checkout_limiter = payment_checkout.CheckoutLimiter(self.clock)
        self.simulation_client = None
        if self.simulation_config is not None:
            self.simulation_client = simulation_client or (
                KaiPayClient(self.simulation_config) if self.payment_checkout_origin is None
                else payment_checkout.CheckoutClient(self.simulation_config, self.payment_checkout_origin))
        # Signed simulated-payment callbacks: off (404) unless configured, and only with the simulation on.
        self.webhook_config = webhook_config if webhook_config is not None else payment_events.WebhookConfig.from_env()
        if self.webhook_config is not None and self.simulation_config is None:
            raise ValueError('invalid_webhook_configuration')
        from settletable.checkout_demo import CheckoutDemoConfig, CheckoutDemoClient
        self.checkout_demo_config = (checkout_demo_config if checkout_demo_config is not None
                                     else CheckoutDemoConfig.from_env())
        # Payback mode counts payments per amount instead of offering checkouts, so those are off.
        self.payment_watch_config = self.payment_watch_client = None
        if self.checkout_demo_config is not None and self.checkout_demo_config.payback:
            from settletable.payment_watch import PaymentWatchClient
            self.payment_watch_config, self.checkout_demo_config = self.checkout_demo_config, None
            self.payment_watch_client = payment_watch_client or PaymentWatchClient(self.payment_watch_config)
        self.checkout_demo_client = ((checkout_demo_client or CheckoutDemoClient(self.checkout_demo_config))
                                     if self.checkout_demo_config else None)
        self.allow_sync_export = (
            bool(allow_sync_export)
            or os.environ.get('SETTLETABLE_ALLOW_SYNC_EXPORT') == '1'
        )
        self._export_threads = {}
        self._export_lock = threading.Lock()
        self._local = threading.local()
        if public_creation_gate is not None:
            self.public_creation_gate = public_creation_gate
        else:
            cfg = public_creation_config or PublicCreationConfig.from_env(self.server_origin)
            self.public_creation_gate = PublicCreationGate(cfg, clock=self.clock)
        # Accounts are off unless configured (SPEC account-auth-routes §2); when off the
        # account cookie is never read and every /api/auth route is 404.
        self.account_config = (accounts.AccountConfig.from_env(self.server_origin)
                               if account_config is accounts.FROM_ENV else account_config)
        google = self.account_config.google if self.account_config is not None else None
        self.google_client = (google_client or (accounts.GoogleOidcClient(google, clock=self.clock)
                                                if google is not None else None))
        if self.account_config is None:
            self.google_client = None
        # HTTP callers fail fast with 503 busy when both hashing slots are taken, so a
        # burst of sign-ins can never park every server thread on the scrypt gate.
        self.password_hasher = password_hasher or ScryptHasher(wait_seconds=0.5)
        self.account_limiter = account_limiter or accounts.RateLimiter(clock=self.clock)
        mail = self.account_config.mail if self.account_config is not None else None
        self.mailer = mailer or (SmtpMailer(mail) if mail is not None else None)
        if self.account_config is None:
            self.mailer = None
        self.mail_worker = MailWorker()
        # Per-process key signing the pending-sign-in cookie; a restart voids pending sign-ins.
        self._oauth_key = secrets.token_bytes(32)
        self._used_oauth_states = {}
        self._used_oauth_lock = threading.Lock()

    def _get_session_ttl(self):
        if getattr(self, 'session_ttl', None) is not None:
            return self.session_ttl
        val = os.environ.get('SETTLETABLE_SESSION_TTL')
        if val:
            try:
                ttl = int(val)
                if 1 <= ttl <= 2592000:
                    return ttl
            except ValueError:
                pass
        return 604800

    def get_ocr_engine(self):
        if self.ocr_engine is not None:
            return self.ocr_engine
        try:
            from settletable.ocr import RapidOcrEngine
            return RapidOcrEngine()
        except Exception:
            raise TransportError('ocr_unavailable', 503)

    def get_notion_client(self):
        if self.notion_client is not None:
            return self.notion_client
        from settletable.notion import NotionHttpClient
        return NotionHttpClient()

    def get_authority(self):
        if not hasattr(self._local, 'authority') or self._local.authority is None:
            self._local.authority = Authority(self.db_path, clock=self.clock, storage_dir=self.storage_dir,
                                              password_hasher=self.password_hasher)
        return self._local.authority

    def close(self):
        self.mail_worker.close()
        self._close_thread_authority()

    def _close_thread_authority(self):
        if hasattr(self._local, 'authority') and self._local.authority is not None:
            try:
                self._local.authority.close()
            except Exception:
                pass
            self._local.authority = None

    def __call__(self, environ, start_response):
        try:
            status_code, headers, body_bytes = self._dispatch(environ)
        except TransportError as e:
            status_code, headers, body_bytes = self._format_error(e.code, e.status)
        except AuthorityError as e:
            status_code = STATUS_MAP.get(e.code, 500)
            status_code, headers, body_bytes = self._format_error(e.code, status_code)
        except Exception:
            status_code, headers, body_bytes = self._format_error('internal_error', 500)

        if self.logger:
            raw_path = environ.get('PATH_INFO', '/')
            if '?' in raw_path:
                raw_path = raw_path.split('?', 1)[0]
            method = environ.get('REQUEST_METHOD', 'GET').upper()
            safe_path = redact_log_string(raw_path)
            qs = environ.get('QUERY_STRING')
            if qs:
                safe_qs = redact_log_string(qs)
                safe_path = f"{safe_path}?{safe_qs}"
            self.logger(f"{method} {safe_path} -> {status_code}")

        status_line = f"{status_code} {self._status_text(status_code)}"
        start_response(status_line, headers)
        if environ.get('REQUEST_METHOD', 'GET').upper() == 'HEAD':
            return []
        return [body_bytes]

    def _status_text(self, code):
        texts = {
            200: 'OK', 201: 'Created', 302: 'Found',
            400: 'Bad Request', 401: 'Unauthorized', 403: 'Forbidden',
            404: 'Not Found', 409: 'Conflict', 411: 'Length Required',
            413: 'Payload Too Large', 429: 'Too Many Requests',
            431: 'Request Header Fields Too Large',
            500: 'Internal Server Error', 501: 'Not Implemented',
            503: 'Service Unavailable',
        }
        return texts.get(code, 'Unknown')

    def _format_error(self, code, status_code):
        headers = [
            ('Content-Type', 'application/json; charset=utf-8'),
            ('Cache-Control', 'no-store'),
            ('X-Content-Type-Options', 'nosniff'),
            ('Referrer-Policy', 'no-referrer'),
        ]
        if status_code == 401:
            headers.append(('WWW-Authenticate', 'Bearer error="invalid_token"'))
        elif status_code == 503:
            headers.append(('Retry-After', '1'))

        payload = {'ok': False, 'error': code, 'detail': None}
        return status_code, headers, serialize_json(payload)

    def _index_response(self):
        return self._html_response('index.html')

    def _html_response(self, filename):
        page_path = STATIC_DIR / filename
        if not page_path.exists():
            raise TransportError('not_found', 404)
        body = versioned_html(page_path.read_bytes())
        return 200, self._static_headers('text/html; charset=utf-8', 'no-store, no-cache, must-revalidate'), body

    def _static_headers(self, content_type, cache_control='no-cache'):
        return [
            ('Content-Type', content_type),
            ('Content-Security-Policy', (
                "default-src 'self'; "
                "script-src 'self' https://challenges.cloudflare.com; "
                "frame-src 'self' https://challenges.cloudflare.com; "
                "connect-src 'self' https://challenges.cloudflare.com; "
                "style-src 'self' 'unsafe-inline'; "
                "img-src 'self' data: blob:; font-src 'self'; "
                "frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
            )),
            ('X-Content-Type-Options', 'nosniff'),
            ('Referrer-Policy', 'no-referrer'),
            ('Cache-Control', cache_control),
        ]

    def _dispatch(self, environ):
        method = environ.get('REQUEST_METHOD', 'GET').upper()
        raw_path = environ.get('PATH_INFO', '/')
        if '?' in raw_path:
            raw_path, qs_extra = raw_path.split('?', 1)
            if not environ.get('QUERY_STRING'):
                environ['QUERY_STRING'] = qs_extra
        path = raw_path.rstrip('/') or '/'

        # 0. Request Header boundaries (single line <= 4KB, total block <= 16KB)
        total_header_bytes = 0
        for k, v in environ.items():
            if k.startswith('HTTP_') or k in ('CONTENT_TYPE', 'CONTENT_LENGTH'):
                line_len = len(k) + len(str(v))
                if line_len > MAX_HEADER_LINE_BYTES:
                    raise TransportError('header_too_large', 431)
                total_header_bytes += line_len
        if total_header_bytes > MAX_TOTAL_HEADERS_BYTES:
            raise TransportError('header_too_large', 431)

        # Health check probe for container orchestrators and reverse proxies
        if method == 'GET' and path in ('/healthz', '/api/healthz'):
            return 200, self._default_headers(), serialize_json({'ok': True, 'status': 'healthy'})

        # 1. Host header validation
        host = environ.get('HTTP_HOST', '')
        if self.allowed_hosts and host not in self.allowed_hosts:
            raise TransportError('invalid_host', 400)

        # KaiPay's callbacks authenticate by signature only, so this route comes before cookies,
        # Authorization, the action header and the origin check, and never reads them.
        if path == payment_events.EVENTS_PATH:
            return self._payment_event(environ, method)

        # 2. Extract credentials
        auth_header = environ.get('HTTP_AUTHORIZATION', '')
        bearer_cred = None
        if auth_header[:7].lower() == 'bearer ':
            bearer_cred = auth_header[7:].strip()

        cookie_header = environ.get('HTTP_COOKIE', '')
        cookie_cred = None
        account_token = None
        oauth_value = None
        if cookie_header:
            cookie = http.cookies.SimpleCookie()
            try:
                cookie.load(cookie_header)
                if 'settletable_session' in cookie:
                    cookie_cred = cookie['settletable_session'].value
            except Exception:
                pass
            if self.account_config is not None:
                account_token = accounts.single_cookie(cookie_header, accounts.ACCOUNT_COOKIE)
                oauth_value = accounts.single_cookie(cookie_header, accounts.OAUTH_COOKIE)

        if bearer_cred and cookie_cred and bearer_cred != cookie_cred:
            raise TransportError('conflicting_credentials', 400)

        active_cred = bearer_cred or cookie_cred
        used_cookie = bool(cookie_cred)

        # 3. CSRF & Action check on mutating requests (POST, DELETE)
        # Note: POST /api/organizer-claims/inspect and POST /api/invitations/inspect are unauthenticated, read-only queries
        # using POST solely to keep sensitive tokens in the request body rather than the URL line.
        is_read_only_post = bool(method == 'POST' and path in ('/api/organizer-claims/inspect', '/api/invitations/inspect'))
        if method in ('POST', 'DELETE') and not is_read_only_post:
            # Missing or chunked body check
            cl_header = environ.get('CONTENT_LENGTH')
            te_header = environ.get('HTTP_TRANSFER_ENCODING')

            if cl_header and te_header:
                raise TransportError('malformed_request', 400)
            if te_header:
                raise TransportError('not_implemented', 501)

            # Mandatory custom header check for all mutating endpoints
            action_hdr = environ.get('HTTP_X_SETTLETABLE_ACTION')
            if action_hdr != '1':
                raise TransportError('missing_action_header', 400)

            # Origin check: required if any cookie was sent (guest or account) OR if unauthenticated browser request
            if used_cookie or not bearer_cred or account_token is not None:
                origin = environ.get('HTTP_ORIGIN')
                if origin:
                    if origin == 'null' or origin.rstrip('/') != self.server_origin:
                        raise TransportError('origin_mismatch', 403)
                else:
                    referer = environ.get('HTTP_REFERER')
                    if referer:
                        parsed = urlparse(referer)
                        ref_origin = f"{parsed.scheme}://{parsed.netloc}".rstrip('/')
                        if ref_origin != self.server_origin:
                            raise TransportError('origin_mismatch', 403)
                    else:
                        # Missing both Origin and Referer on browser-context mutating request
                        raise TransportError('origin_mismatch', 403)

        # Read body for POST
        body_data = None
        raw_image_body = None
        is_image_upload = bool(method == 'POST' and (
            re.fullmatch(r'/api/meals/[A-Za-z0-9_-]+/ocr/extract', path) or
            re.fullmatch(r'/api/meals/[A-Za-z0-9_-]+/receipt/photo', path)
        ))
        if method == 'POST':
            cl = environ.get('CONTENT_LENGTH')
            if not cl:
                raise TransportError('missing_content_length', 411)
            try:
                length = int(cl)
            except ValueError:
                raise TransportError('malformed_request', 400)
            max_limit = MAX_IMAGE_BYTES if is_image_upload else MAX_BODY_BYTES
            if length > max_limit:
                raise TransportError('payload_too_large', 413)

            wsgi_input = environ.get('wsgi.input')
            raw_body = wsgi_input.read(length) if wsgi_input else b''
            if len(raw_body) != length:
                raise TransportError('malformed_request', 400)

            if is_image_upload:
                raw_image_body = raw_body
            else:
                body_data = parse_strict_json(raw_body) if raw_body else {}

        # 4. Route matching
        authority = self.get_authority()

        # Account sign-in (SPEC account-auth-routes). Only when accounts are on, and never
        # for bearer requests, which keep their guest-only semantics exactly.
        account_cred = None
        if self.account_config is not None:
            if bearer_cred:
                account_token = None
            if account_token:
                account_cred = AccountCredential(account_token)
            account_response = self._dispatch_accounts(
                authority, environ, method, path, body_data, account_token, oauth_value,
                account_cred, active_cred, used_cookie)
            if account_response is not None:
                return account_response
            if account_cred is not None:
                m_resolve = _ACCOUNT_RESOLVED_MEAL_ROUTE.fullmatch(path)
                if m_resolve and not (method == 'POST' and m_resolve.group(2) == 'join-requests'):
                    active_cred = self._resolve_meal_credential(
                        authority, m_resolve.group(1), active_cred, account_cred)

        # The shell, and the privacy policy and terms, which are static and work without JavaScript
        if method in ('GET', 'HEAD') and path in PUBLIC_PAGES:
            return self._html_response(PUBLIC_PAGES[path])

        # Static asset serving (HTML shell and static files)
        if method == 'GET':
            # GET /invite/{token} serves HTML shell for invitation landing
            m_inv_shell = re.fullmatch(r'/invite/([A-Za-z0-9_-]{43})', path)
            if m_inv_shell:
                return self._index_response()

            # GET /join/{meal_id} serves HTML shell for general meal join landing
            m_join_shell = re.fullmatch(r'/join/([A-Za-z0-9_-]+)', path)
            if m_join_shell:
                return self._index_response()

            # GET /claim-organizer/{token} or /claim/{token} serves HTML shell for organizer claim landing
            m_claim_shell = re.fullmatch(r'/(?:claim-organizer|claim)/([A-Za-z0-9_-]{43})', path)
            if m_claim_shell:
                return self._index_response()

            # GET /static/{filename}
            m_stat = re.fullmatch(r'/static/([A-Za-z0-9_.-]+)', path)
            if m_stat:
                filename = m_stat.group(1)
                if filename in STATIC_FILES:
                    fpath = STATIC_DIR / filename
                    if fpath.exists():
                        body = fpath.read_bytes()
                        # Long-lived caching only when the request names this exact content.
                        # An old, wrong or missing version gets the current file with no-store:
                        # Cloudflare stretches no-cache to a 4-hour browser cache, which would
                        # pin today's bytes under another build's URL (review finding 1).
                        requested = parse_qs(environ.get('QUERY_STRING') or '').get('v', [None])[0]
                        cache_control = (_IMMUTABLE_CACHE if requested == content_version(body)
                                         else 'no-store')
                        return 200, self._static_headers(STATIC_FILES[filename], cache_control), body
                raise TransportError('not_found', 404)

            # The service worker must live at the root to cover every page. no-store, because a copy
            # held by Cloudflare would keep browsers on an old build.
            if path == '/sw.js':
                shell = versioned_html((STATIC_DIR / 'index.html').read_bytes())
                body = versioned_html((STATIC_DIR / 'sw.js').read_bytes()).replace(
                    b'__SHELL_VERSION__', content_version(shell).encode('ascii'))
                return 200, self._static_headers('application/javascript; charset=utf-8', 'no-store'), body

            if path == '/manifest.webmanifest':
                body = versioned_html((STATIC_DIR / 'manifest.webmanifest').read_bytes())
                return 200, self._static_headers('application/manifest+json; charset=utf-8', 'no-store'), body

            if path == '/favicon.ico':
                fav = STATIC_DIR / 'logo.png'
                if fav.exists():
                    return 200, self._static_headers('image/png', 'no-cache'), fav.read_bytes()
                return 204, self._default_headers(), b''

            # GET /api/public-config
            if path == '/api/public-config':
                cfg = self.public_creation_gate.config
                out = {
                    'ok': True,
                    'public_creation_enabled': bool(cfg.enabled),
                    'turnstile_sitekey': cfg.turnstile_sitekey,
                    'max_diners': cfg.max_public_diners,
                }
                if self.account_config is not None:
                    out['accounts_enabled'] = True
                    out['google_signin_enabled'] = self.google_client is not None
                    if self.mailer is not None:
                        out['password_reset_enabled'] = True
                return 200, self._default_headers(), serialize_json(out)

        # Unauthenticated invitation inspection:
        # 1. POST /api/invitations/inspect (token in JSON body to prevent URL logging)
        if path == '/api/invitations/inspect' and method == 'POST':
            token = (body_data or {}).get('invitation_token') or (body_data or {}).get('token') or environ.get('HTTP_X_SETTLETABLE_INVITATION_TOKEN')
            if not token or not isinstance(token, str):
                raise TransportError('invalid_invitation', 400)
            res = authority.inspect_invitation(token)
            out = {
                'ok': True,
                'valid': res.valid,
                'meal_id': res.meal_id,
                'participant_name': res.participant_name,
                'expires': res.expires,
                'reason': res.reason,
            }
            return 200, self._default_headers(), serialize_json(out)

        # 2. Legacy/direct GET /api/invitations/{token}
        m = re.fullmatch(r'/api/invitations/([A-Za-z0-9_-]{43})', path)
        if m and method == 'GET':
            token = m.group(1)
            res = authority.inspect_invitation(token)
            out = {
                'ok': True,
                'valid': res.valid,
                'meal_id': res.meal_id,
                'participant_name': res.participant_name,
                'expires': res.expires,
                'reason': res.reason,
            }
            return 200, self._default_headers(), serialize_json(out)

        # Organizer claim inspection:
        # 1. POST /api/organizer-claims/inspect (token in JSON body to prevent URL logging)
        if path == '/api/organizer-claims/inspect' and method == 'POST':
            token = (body_data or {}).get('claim_token') or environ.get('HTTP_X_SETTLETABLE_CLAIM_TOKEN')
            if not token or not isinstance(token, str):
                raise TransportError('invalid_organizer_claim', 400)
            res = authority.inspect_organizer_claim(token)
            out = {
                'ok': True,
                'valid': res.valid,
                'meal_id': res.meal_id,
                'organizer_id': res.organizer_id,
                'organizer_name': res.organizer_name,
                'expires': res.expires,
                'reason': res.reason,
            }
            return 200, self._default_headers(), serialize_json(out)

        # 2. Legacy/direct GET /api/organizer-claims/{token}
        m_org_claim_inspect = re.fullmatch(r'/api/organizer-claims/([A-Za-z0-9_-]{43})', path)
        if m_org_claim_inspect and method == 'GET':
            token = m_org_claim_inspect.group(1)
            res = authority.inspect_organizer_claim(token)
            out = {
                'ok': True,
                'valid': res.valid,
                'meal_id': res.meal_id,
                'organizer_id': res.organizer_id,
                'organizer_name': res.organizer_name,
                'expires': res.expires,
                'reason': res.reason,
            }
            return 200, self._default_headers(), serialize_json(out)

        # Clear / Exit Session POST /api/session/clear or POST /api/meals/{meal_id}/session/exit
        if method == 'POST' and (path in ('/api/session/clear', '/api/session/exit') or re.fullmatch(r'/api/meals/([A-Za-z0-9_-]+)/session/exit', path)):
            headers = self._default_headers()
            headers.append(('Set-Cookie', 'settletable_session=; HttpOnly; Secure; SameSite=Strict; Path=/; Max-Age=0; Expires=Thu, 01 Jan 1970 00:00:00 GMT'))
            return 200, headers, serialize_json({'ok': True, 'cleared': True})

        # Redeem invitation:
        # POST /api/meals/{meal_id}/invitations/redeem (token in JSON body to prevent URL logging) OR
        # POST /api/meals/{meal_id}/invitations/{token}/redeem (legacy URL path)
        m_inv_redeem_path = re.fullmatch(r'/api/meals/([A-Za-z0-9_-]+)/invitations/([A-Za-z0-9_-]{43})/redeem', path)
        m_inv_redeem_body = re.fullmatch(r'/api/meals/([A-Za-z0-9_-]+)/invitations/redeem', path)
        if (m_inv_redeem_path or m_inv_redeem_body) and method == 'POST':
            if m_inv_redeem_path:
                meal_id, token = m_inv_redeem_path.group(1), m_inv_redeem_path.group(2)
            else:
                meal_id = m_inv_redeem_body.group(1)
                token = (body_data or {}).get('invitation_token') or (body_data or {}).get('token') or environ.get('HTTP_X_SETTLETABLE_INVITATION_TOKEN')
                if not token or not isinstance(token, str):
                    raise TransportError('invalid_invitation', 400)
            session_ttl = self._get_session_ttl()
            session_grant = authority.redeem_invitation(token, meal_id, session_ttl=session_ttl)
            out = {
                'ok': True,
                'meal_id': meal_id,
                'participant_id': session_grant.participant_id,
            }
            out.update(self._link_new_seat(authority, account_cred, session_grant.credential, meal_id))
            headers = self._default_headers()
            headers.append(self._guest_cookie(session_grant.credential, session_ttl, out.get('account_linked') is True))
            return 200, headers, serialize_json(out)

        # Create Join Request POST /api/meals/{meal_id}/join-requests
        m = re.fullmatch(r'/api/meals/([A-Za-z0-9_-]+)/join-requests', path)
        if m and method == 'POST':
            meal_id = m.group(1)
            display_name = body_data.get('display_name')
            if not isinstance(display_name, str):
                raise TransportError('invalid_input', 400)
            req_id, token, part_id, name = authority.create_join_request(meal_id, display_name)
            headers = self._default_headers()
            out = {
                'ok': True,
                'request_id': req_id,
                'claim_token': token,
                'participant_id': part_id,
                'display_name': name,
                'status': 'pending',
            }
            return 201, headers, serialize_json(out)

        # Inspect Join Request GET /api/meals/{meal_id}/join-requests/{request_id}
        m = re.fullmatch(r'/api/meals/([A-Za-z0-9_-]+)/join-requests/([A-Za-z0-9_-]+)', path)
        if m and method == 'GET':
            meal_id, request_id = m.group(1), m.group(2)
            qs = environ.get('QUERY_STRING', '')
            parsed_qs = parse_qs(qs)
            claim_token = parsed_qs.get('claim_token', [''])[0] or environ.get('HTTP_X_CLAIM_TOKEN', '')
            if not claim_token:
                raise TransportError('invalid_input', 400)
            info = authority.inspect_join_request(meal_id, request_id, claim_token)
            headers = self._default_headers()
            return 200, headers, serialize_json({'ok': True, **info})

        # Cancel Join Request POST /api/meals/{meal_id}/join-requests/{request_id}/cancel
        m = re.fullmatch(r'/api/meals/([A-Za-z0-9_-]+)/join-requests/([A-Za-z0-9_-]+)/cancel', path)
        if m and method == 'POST':
            meal_id, request_id = m.group(1), m.group(2)
            claim_token = body_data.get('claim_token') or environ.get('HTTP_X_CLAIM_TOKEN', '')
            if not isinstance(claim_token, str) or not claim_token:
                raise TransportError('invalid_input', 400)
            authority.cancel_join_request(meal_id, request_id, claim_token)
            headers = self._default_headers()
            return 200, headers, serialize_json({'ok': True, 'status': 'cancelled'})

        # Claim Join Request POST /api/meals/{meal_id}/join-requests/{request_id}/claim
        m = re.fullmatch(r'/api/meals/([A-Za-z0-9_-]+)/join-requests/([A-Za-z0-9_-]+)/claim', path)
        if m and method == 'POST':
            meal_id, request_id = m.group(1), m.group(2)
            claim_token = body_data.get('claim_token')
            if not isinstance(claim_token, str):
                raise TransportError('invalid_input', 400)
            session_ttl = self._get_session_ttl()
            session_grant = authority.claim_join_request(meal_id, request_id, claim_token, session_ttl=session_ttl)
            out = {
                'ok': True,
                'meal_id': meal_id,
                'participant_id': session_grant.participant_id,
                'status': 'claimed',
            }
            out.update(self._link_new_seat(authority, account_cred, session_grant.credential, meal_id))
            headers = self._default_headers()
            headers.append(self._guest_cookie(session_grant.credential, session_ttl, out.get('account_linked') is True))
            return 200, headers, serialize_json(out)

        # Claim Organizer Session:
        # POST /api/meals/{meal_id}/organizer-claims/claim (token in JSON body to prevent URL logging) OR
        # POST /api/meals/{meal_id}/organizer-claims/{token}/claim (legacy URL path)
        m_org_claim_redeem_path = re.fullmatch(r'/api/meals/([A-Za-z0-9_-]+)/organizer-claims/([A-Za-z0-9_-]{43})/claim', path)
        m_org_claim_redeem_body = re.fullmatch(r'/api/meals/([A-Za-z0-9_-]+)/organizer-claims/claim', path)
        if (m_org_claim_redeem_path or m_org_claim_redeem_body) and method == 'POST':
            if m_org_claim_redeem_path:
                meal_id, token = m_org_claim_redeem_path.group(1), m_org_claim_redeem_path.group(2)
            else:
                meal_id = m_org_claim_redeem_body.group(1)
                token = (body_data or {}).get('claim_token') or environ.get('HTTP_X_SETTLETABLE_CLAIM_TOKEN')
                if not token or not isinstance(token, str):
                    raise TransportError('invalid_organizer_claim', 400)
            session_ttl = self._get_session_ttl()
            session_grant = authority.claim_organizer_session(token, meal_id, session_ttl=session_ttl)
            out = {
                'ok': True,
                'meal_id': meal_id,
                'participant_id': session_grant.participant_id,
                'status': 'claimed',
            }
            # Claiming re-keys the organizer seat, which evicts any account bound to it
            # (Phase 1 I6); a signed-in claimer is re-bound here.
            out.update(self._link_new_seat(authority, account_cred, session_grant.credential, meal_id))
            headers = self._default_headers()
            headers.append(self._guest_cookie(session_grant.credential, session_ttl, out.get('account_linked') is True))
            return 200, headers, serialize_json(out)

        # Public Self-Service Meal Creation POST /api/meals/public-create
        if path == '/api/meals/public-create' and method == 'POST':
            if not self.public_creation_gate.config.enabled:
                raise TransportError('public_creation_disabled', 503)

            client_ip = self.public_creation_gate.get_client_ip(environ)

            # 1. Idempotency Cache Lookup (bypass rate limiter for completed retries)
            idempotency_key = (body_data or {}).get('idempotency_key')
            if idempotency_key is not None:
                if not isinstance(idempotency_key, str) or len(idempotency_key) > 64 or not re.fullmatch(r'[A-Za-z0-9_-]+', idempotency_key):
                    raise TransportError('invalid_input', 400)
                status, cached_res = self.public_creation_gate.check_idempotency(client_ip, idempotency_key)
                if status == 'completed' and cached_res:
                    headers = self._default_headers()
                    session_ttl = self._get_session_ttl()
                    org_cred = cached_res.get('sessions', [{}])[0].get('credential')
                    if org_cred:
                        # Clear only when this request's own account holds the seat; a replay from
                        # a signed-out or different browser gets the guest cookie as before.
                        linked = (cached_res.get('account_linked') is True and account_cred is not None
                                  and self._seat(authority, account_cred, cached_res.get('meal_id')) is not None)
                        headers.append(self._guest_cookie(org_cred, session_ttl, linked))
                    return 201, headers, serialize_json(cached_res)
                elif status == 'in_progress':
                    raise TransportError('creation_in_progress', 409)

            # 2. IP Rate Limiting (evaluated for new requests or retries before completion)
            allowed, retry_after = self.public_creation_gate.check_rate_limit(client_ip)
            if not allowed:
                headers = self._default_headers()
                headers.append(('Retry-After', str(retry_after)))
                out = {
                    'ok': False,
                    'error': 'rate_limit_exceeded',
                    'retry_after': retry_after,
                    'message': 'Rate limit exceeded. Please wait before creating another meal.',
                }
                return 429, headers, serialize_json(out)

            # 3. Turnstile Bot Verification
            turnstile_token = (body_data or {}).get('turnstile_token')
            valid, err_code = self.public_creation_gate.verify_turnstile(turnstile_token, client_ip, idempotency_key)
            if not valid:
                self.public_creation_gate.clear_idempotency_entry(client_ip, idempotency_key)
                raise TransportError(err_code or 'turnstile_verification_failed', 400)

            # 4. Global Capacity Check
            cap_ok, cap_err = self.public_creation_gate.check_capacity(authority)
            if not cap_ok:
                self.public_creation_gate.clear_idempotency_entry(client_ip, idempotency_key)
                status_code = 429 if cap_err == 'daily_capacity_exceeded' else (507 if cap_err == 'capacity_exceeded' else 500)
                raise TransportError(cap_err or 'capacity_exceeded', status_code)

            # 5. Input Validation & Bounds
            raw_title = (body_data or {}).get('meal_title')
            raw_org = (body_data or {}).get('organizer_name')
            raw_diners = (body_data or {}).get('diners')
            try:
                title, org_name, diner_names = self.public_creation_gate.validate_inputs(raw_title, raw_org, raw_diners)
            except ValueError as ve:
                self.public_creation_gate.clear_idempotency_entry(client_ip, idempotency_key)
                err_str = str(ve)
                raise TransportError(err_str, 409 if err_str == 'ambiguous_participant_name' else 400)

            # 6. Generate Unguessable Meal ID
            raw_custom_id = (body_data or {}).get('custom_meal_id')
            is_loopback = (
                environ.get('REMOTE_ADDR') in ('127.0.0.1', '::1', 'localhost', 'testclient')
                and not any(h in environ for h in (
                    'HTTP_X_FORWARDED_FOR', 'HTTP_X_FORWARDED_HOST', 'HTTP_X_FORWARDED_PROTO',
                    'HTTP_FORWARDED', 'HTTP_X_REAL_IP', 'HTTP_CF_CONNECTING_IP',
                    'HTTP_TRUE_CLIENT_IP', 'HTTP_X_CLUSTER_CLIENT_IP'
                ))
            )
            meal_id = self.public_creation_gate.generate_meal_id(
                title, authority, custom_meal_id=raw_custom_id, is_loopback=is_loopback
            )

            # 7. Construct Participants & Provision Meal
            parts = [Participant('O', org_name, True)]
            for idx, d_name in enumerate(diner_names):
                parts.append(Participant(f"D{idx+1}", d_name, False))

            session_ttl = self._get_session_ttl()
            try:
                creator_account = self._valid_account(authority, account_cred)
                b_res = authority.bootstrap(
                    meal_id,
                    tuple(parts),
                    session_ttl=session_ttl,
                    max_total_meals=self.public_creation_gate.config.max_total_meals,
                    max_meals_per_day=self.public_creation_gate.config.max_meals_per_day,
                    account=creator_account,
                )
            except Exception:
                self.public_creation_gate.clear_idempotency_entry(client_ip, idempotency_key)
                raise

            # 8. Record Creation Success in Rate Tracking
            self.public_creation_gate.record_creation_success(client_ip)

            # 9. Format Response & Set-Cookie
            organizer_session = next(s for s, p in zip(b_res.sessions, parts) if p.organizer)
            headers = self._default_headers()
            headers.append(self._guest_cookie(organizer_session.credential, session_ttl, creator_account is not None))
            out = {
                'ok': True,
                'meal_id': b_res.meal_id,
                'meal_title': title,
                'organizer_id': organizer_session.participant_id,
                'organizer_name': org_name,
                'sessions': [{'participant_id': organizer_session.participant_id, 'credential': organizer_session.credential}],
            }
            if b_res.organizer_claim:
                out['organizer_claim'] = {
                    'token': b_res.organizer_claim.token,
                    'expires': b_res.organizer_claim.expires,
                    'claim_url': f"{self.server_origin}/#/claim-organizer/{b_res.organizer_claim.token}",
                }
            if account_cred is not None:
                out['account_linked'] = creator_account is not None

            self.public_creation_gate.store_idempotency_result(client_ip, idempotency_key, out)
            return 201, headers, serialize_json(out)

        # Bootstrap POST /api/meals/{meal_id}/bootstrap
        m = re.fullmatch(r'/api/meals/([A-Za-z0-9_-]+)/bootstrap', path)
        if m and method == 'POST':
            # Ingress/Proxy header protection: a reverse proxy forwarding requests to loopback
            # would make untrusted external calls appear to originate from 127.0.0.1.
            # Reject if any proxy forwarding headers are present (including Cloudflare and CDN client IP headers).
            proxy_headers = (
                'HTTP_X_FORWARDED_FOR', 'HTTP_X_FORWARDED_HOST',
                'HTTP_X_FORWARDED_PROTO', 'HTTP_FORWARDED', 'HTTP_X_REAL_IP',
                'HTTP_CF_CONNECTING_IP', 'HTTP_TRUE_CLIENT_IP', 'HTTP_X_CLUSTER_CLIENT_IP'
            )
            if any(h in environ for h in proxy_headers):
                raise TransportError('forbidden', 403)

            remote_addr = environ.get('REMOTE_ADDR', '')
            if remote_addr not in ('127.0.0.1', '::1', 'localhost', 'testclient'):
                raise TransportError('forbidden', 403)
            meal_id = m.group(1)
            raw_participants = body_data.get('participants')
            if not isinstance(raw_participants, list) or not raw_participants:
                raise TransportError('invalid_input', 400)
            try:
                parts = []
                for p in raw_participants:
                    if not isinstance(p, dict):
                        raise TransportError('invalid_input', 400)
                    parts.append(Participant(p['id'], p['name'], p.get('organizer', False)))
            except (KeyError, TypeError):
                raise TransportError('invalid_input', 400)
            session_ttl = self._get_session_ttl()
            creator_account = self._valid_account(authority, account_cred)
            b_res = authority.bootstrap(meal_id, tuple(parts), session_ttl=session_ttl, account=creator_account)
            organizer_session = next(s for s, p in zip(b_res.sessions, parts) if p.organizer)
            headers = self._default_headers()
            headers.append(self._guest_cookie(organizer_session.credential, session_ttl, creator_account is not None))
            # Defense against credential exposure: Never return all participant credentials
            # to an untrusted client. Only the provisioned organizer session is returned.
            # Diners must join via explicit invitations (issue_invitation -> redeem_invitation).
            out = {
                'ok': True,
                'meal_id': b_res.meal_id,
                'organizer_id': organizer_session.participant_id,
                'sessions': [{'participant_id': organizer_session.participant_id, 'credential': organizer_session.credential}],
            }
            if b_res.organizer_claim:
                out['organizer_claim'] = {
                    'token': b_res.organizer_claim.token,
                    'expires': b_res.organizer_claim.expires,
                    'claim_url': f"{self.server_origin}/#/claim-organizer/{b_res.organizer_claim.token}",
                }
            if account_cred is not None:
                out['account_linked'] = creator_account is not None
            return 201, headers, serialize_json(out)

        # Snapshot GET /api/meals/{meal_id}/snapshot
        m = re.fullmatch(r'/api/meals/([A-Za-z0-9_-]+)/snapshot', path)
        if m and method == 'GET':
            if not active_cred:
                raise TransportError('invalid_session', 401)
            meal_id = m.group(1)
            part_id, is_org = authority.authenticate(active_cred, meal_id)
            snapshot = authority.snapshot(active_cred, meal_id)
            out = asdict(snapshot)
            out['ok'] = True
            out['current_participant_id'] = part_id
            out['is_organizer'] = is_org
            out['payment_simulation_enabled'] = self.simulation_config is not None
            if self.payment_checkout_origin is not None:
                out['payment_checkout_enabled'] = True
            if account_cred is not None:
                # Only when an account cookie took part in resolution: did this request act
                # through the account's seat (True) or the guest cookie (False)?
                out['account_seat'] = active_cred is account_cred
            # A static, organizer-only flag. Demo status is never read on this 3 s path.
            out['checkout_demo_enabled'] = self.checkout_demo_config is not None and bool(is_org)
            if self.checkout_demo_config is not None and self.checkout_demo_config.observed and is_org:
                # Observed-evidence mode, organizer only: the card shows observed copy before its first read.
                out['checkout_demo_observed'] = True
                if self.checkout_demo_config.multi:
                    # Multi-diner observed mode, organizer only: one card per diner before the first read.
                    out['checkout_demo_multi'] = True
            if self.payment_watch_config is not None:
                from settletable.payment_watch import watch_snapshot
                out.update(watch_snapshot(authority, active_cred, meal_id))
            return 200, self._default_headers(), serialize_json(out)

        # Allocation simulation has its own organizer/self permission boundary.
        m_sim = re.fullmatch(r'/api/meals/([A-Za-z0-9][A-Za-z0-9_.:-]{0,63})/participants/([A-Za-z0-9][A-Za-z0-9_.:-]{0,63})/payment-simulation', path)
        if m_sim and method in ('POST', 'GET'):
            if not active_cred:
                raise TransportError('invalid_session', 401)
            if self.simulation_config is None:
                # Authenticate before disclosing even the feature's availability.
                authority.authenticate(active_cred, m_sim.group(1))
                raise TransportError('simulation_disabled', 503)
            if method == 'POST' and body_data != {}:
                raise TransportError('invalid_input', 400)
            from settletable.payment_simulation import perform_simulation
            target = (authority, active_cred, *m_sim.groups(), self.simulation_config, self.simulation_client)
            if method == 'GET' and self.payment_checkout_origin is not None:
                result = payment_checkout.read_status(*target)
            else:
                result = perform_simulation(*target, initiate=method == 'POST')
            code, result = self._shown_simulation(authority, result)
            return code, self._default_headers(), serialize_json({'ok': True, 'payment_simulation': result})

        # "Pay with KaiPay": the diner for their own share, the organizer for anyone.
        m_pay = re.fullmatch(r'/api/meals/([A-Za-z0-9][A-Za-z0-9_.:-]{0,63})/participants/([A-Za-z0-9][A-Za-z0-9_.:-]{0,63})/payment-checkout', path)
        if m_pay and method == 'POST':
            if not active_cred:
                raise TransportError('invalid_session', 401)
            if self.payment_checkout_origin is None:
                # Authenticate before disclosing even the feature's availability.
                authority.authenticate(active_cred, m_pay.group(1))
                raise TransportError('checkout_disabled', 503)
            if body_data != {}:
                raise TransportError('invalid_input', 400)
            try:
                result, link = payment_checkout.perform_checkout(
                    authority, active_cred, *m_pay.groups(), self.simulation_config, self.simulation_client,
                    self.payment_checkout_limiter)
            except payment_checkout.CheckoutRefused as refused:
                if refused.retry_after is None:
                    raise TransportError(refused.code) from None
                return self._refused_for_now(refused.code, refused.retry_after)
            code, result = self._shown_simulation(authority, result)
            return code, self._default_headers(), serialize_json(
                {'ok': True, 'checkout_url': link, 'payment_simulation': result})

        # Experimental synthetic checkout demo: organizer only, display only.
        m_demo = re.fullmatch(r'/api/meals/([A-Za-z0-9][A-Za-z0-9_.:-]{0,63})/checkout-demo', path)
        if m_demo and method in ('POST', 'GET'):
            if not active_cred:
                raise TransportError('invalid_session', 401)
            meal_id = m_demo.group(1)
            if self.checkout_demo_config is None:
                # Authenticate before disclosing even the feature's availability.
                authority.authenticate(active_cred, meal_id)
                raise TransportError('checkout_demo_disabled', 503)
            from settletable import checkout_demo
            if method == 'POST':
                # Multi-diner mode adds exactly one key: the exact amount to pay that the organizer saw.
                multi = self.checkout_demo_config.multi
                if multi:
                    # Authenticate the organizer before judging the body, so within this mode the
                    # body's shape tells a diner or an unauthenticated caller nothing. The other
                    # modes still judge the body first (see docs/checkout-demo.md).
                    _, is_org = authority.authenticate(active_cred, meal_id)
                    if not is_org:
                        raise TransportError('forbidden', 403)
                keys = {'sender_id', 'amount_sen', 'pay_sen'} if multi else {'sender_id', 'amount_sen'}
                if (type(body_data) is not dict or set(body_data) != keys
                        or type(body_data['sender_id']) is not str
                        or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}', body_data['sender_id'])
                        or type(body_data['amount_sen']) is not int
                        or not 1 <= body_data['amount_sen'] <= 1_000_000_000
                        or (multi and (type(body_data['pay_sen']) is not int
                                       or not 1 <= body_data['pay_sen'] <= body_data['amount_sen']))):
                    raise TransportError('invalid_input', 400)
                result = checkout_demo.request_checkout_demo(
                    authority, active_cred, meal_id, self.checkout_demo_config, self.checkout_demo_client,
                    body_data['sender_id'], body_data['amount_sen'], body_data['pay_sen'] if multi else None)
            else:
                result = checkout_demo.checkout_demo_status(
                    authority, active_cred, meal_id, self.checkout_demo_config, self.checkout_demo_client)
            intent = result['intent']
            uncertain = result['lastCheck'] == 'BUSY' or (intent is not None and intent['state'] == 'REQUEST_UNKNOWN')
            if self.checkout_demo_config.multi:
                uncertain = uncertain or any(i['state'] == 'REQUEST_UNKNOWN' for i in result['intents'])
            return 202 if uncertain else 200, self._default_headers(), serialize_json({'ok': True, 'checkout_demo': result})

        # Payback mode: count TNG payments per amount. Organizer only; a count never confirms anything.
        m_watch = re.fullmatch(r'/api/meals/([A-Za-z0-9][A-Za-z0-9_.:-]{0,63})/payment-watch', path)
        if m_watch and method in ('POST', 'GET'):
            if not active_cred:
                raise TransportError('invalid_session', 401)
            _, is_org = authority.authenticate(active_cred, m_watch.group(1))
            if self.payment_watch_config is None:
                raise TransportError('payment_watch_disabled', 503)
            if not is_org:
                raise TransportError('forbidden', 403)
            if method == 'POST' and body_data not in (None, {}):
                raise TransportError('invalid_input', 400)  # the server picks the amounts
            from settletable import payment_watch
            run = payment_watch.start_watching if method == 'POST' else payment_watch.watch_status
            return 200, self._default_headers(), serialize_json({'ok': True, 'payment_watch': run(
                authority, active_cred, m_watch.group(1), self.payment_watch_config, self.payment_watch_client)})

        # Rotate Session POST /api/meals/{meal_id}/session/rotate
        m = re.fullmatch(r'/api/meals/([A-Za-z0-9_-]+)/session/rotate', path)
        if m and method == 'POST':
            if not active_cred:
                raise TransportError('invalid_session', 401)
            meal_id = m.group(1)
            session_ttl = self._get_session_ttl()
            new_grant = authority.rotate_session(active_cred, meal_id, session_ttl=session_ttl)
            headers = self._default_headers()
            headers.append(('Set-Cookie', f'settletable_session={new_grant.credential}; HttpOnly; Secure; SameSite=Strict; Path=/; Max-Age={session_ttl}'))
            out = {
                'ok': True,
                'participant_id': new_grant.participant_id,
            }
            # Only return raw bearer credential if request was authenticated via Bearer token (programmatic client).
            # Cookie-authenticated browser clients receive the credential strictly via HttpOnly cookie to prevent XSS exfiltration.
            if bearer_cred and not used_cookie:
                out['credential'] = new_grant.credential
            return 200, headers, serialize_json(out)

        # Issue Organizer Recovery Link POST /api/meals/{meal_id}/organizer-claims
        m_org_claim_issue = re.fullmatch(r'/api/meals/([A-Za-z0-9_-]+)/organizer-claims', path)
        if m_org_claim_issue and method == 'POST':
            if not active_cred:
                raise TransportError('invalid_session', 401)
            meal_id = m_org_claim_issue.group(1)
            claim_ttl = body_data.get('claim_ttl', self._get_session_ttl())
            if not isinstance(claim_ttl, int) or not (1 <= claim_ttl <= 2592000):
                raise TransportError('invalid_input', 400)
            grant = authority.issue_organizer_recovery(active_cred, meal_id, claim_ttl=claim_ttl)
            out = {
                'ok': True,
                'meal_id': grant.meal_id,
                'token': grant.token,
                'expires': grant.expires,
                'issue_id': grant.issue_id,
                'claim_url': f"{self.server_origin}/#/claim-organizer/{grant.token}",
            }
            return 201, self._default_headers(), serialize_json(out)

        # Issue Invitation POST /api/meals/{meal_id}/invitations
        m = re.fullmatch(r'/api/meals/([A-Za-z0-9_-]+)/invitations', path)
        if m and method == 'POST':
            if not active_cred:
                raise TransportError('invalid_session', 401)
            meal_id = m.group(1)
            participant_id = body_data.get('participant_id')
            invite_ttl = body_data.get('invite_ttl', 86400)
            issue_id = body_data.get('issue_id')
            grant = authority.issue_invitation(active_cred, meal_id, participant_id,
                                               invite_ttl=invite_ttl, issue_id=issue_id)
            out = {
                'ok': True,
                'meal_id': grant.meal_id,
                'participant_id': grant.participant_id,
                'token': grant.token,
                'expires': grant.expires,
                'invite_url': f"{self.server_origin}/#/invite/{grant.token}",
            }
            return 201, self._default_headers(), serialize_json(out)

        # List Join Requests GET /api/meals/{meal_id}/join-requests
        m = re.fullmatch(r'/api/meals/([A-Za-z0-9_-]+)/join-requests', path)
        if m and method == 'GET':
            if not active_cred:
                raise TransportError('invalid_session', 401)
            meal_id = m.group(1)
            reqs = authority.list_join_requests(active_cred, meal_id)
            out = {
                'ok': True,
                'join_requests': [asdict(r) for r in reqs],
            }
            return 200, self._default_headers(), serialize_json(out)

        # Review Join Request POST /api/meals/{meal_id}/join-requests/{request_id}/review
        m = re.fullmatch(r'/api/meals/([A-Za-z0-9_-]+)/join-requests/([A-Za-z0-9_-]+)/review', path)
        if m and method == 'POST':
            if not active_cred:
                raise TransportError('invalid_session', 401)
            meal_id, request_id = m.group(1), m.group(2)
            action = body_data.get('action')
            if not isinstance(action, str):
                raise TransportError('invalid_input', 400)
            status = authority.review_join_request(active_cred, meal_id, request_id, action)
            out = {
                'ok': True,
                'request_id': request_id,
                'status': status,
            }
            return 200, self._default_headers(), serialize_json(out)

        # Apply Command POST /api/meals/{meal_id}/apply
        m = re.fullmatch(r'/api/meals/([A-Za-z0-9_-]+)/apply', path)
        if m and method == 'POST':
            if not active_cred:
                raise TransportError('invalid_session', 401)
            meal_id = m.group(1)
            # Earlier transports normalized invalid explicit scopes. Permit only
            # exact accepted-command replay under that historical normalization;
            # never use it to accept a new silently widened adjustment.
            legacy_scope = False
            omitted_scope_ids = []
            if isinstance(body_data, dict) and body_data.get('kind') == 'ReplaceReceipt':
                rcpt = body_data.get('receipt')
                if isinstance(rcpt, dict):
                    raw_items = rcpt.get('items', [])
                    raw_adjustments = rcpt.get('adjustments', [])
                    if not isinstance(raw_items, list) or not isinstance(raw_adjustments, list):
                        raise TransportError('invalid_input', 400)
                    ids = {i.get('id') for i in raw_items if isinstance(i, dict) and isinstance(i.get('id'), str)}
                    for index, adj in enumerate(raw_adjustments, start=1):
                        if isinstance(adj, dict) and adj.get('scope_mode') is None and adj.get('eligible_item_ids') is None:
                            omitted_scope_ids.append(str(adj.get('id') or f'adj-{index}'))
                        if isinstance(adj, dict) and adj.get('scope_mode') is None and adj.get('eligible_item_ids') is not None:
                            scope = adj['eligible_item_ids']
                            if not isinstance(scope, list) or not scope or any(not isinstance(i, str) or i not in ids for i in scope):
                                legacy_scope = True
            command = self._build_command(body_data, legacy_scope=legacy_scope)
            accepted = authority.apply(active_cred, meal_id, command, replay_only=legacy_scope,
                                       omitted_scope_ids=tuple(omitted_scope_ids))
            out = {
                'ok': True,
                'kind': accepted.kind,
                'revision': accepted.revision,
                'financial_revision': accepted.financial_revision,
                'changed_claims': accepted.changed_claims,
                'calculation': accepted.calculation,
            }
            if getattr(accepted, 'contribution_id', None) is not None:
                out['contribution_id'] = accepted.contribution_id
            if getattr(accepted, 'transfer_id', None) is not None:
                out['transfer_id'] = accepted.transfer_id
            if getattr(accepted, 'report_id', None) is not None:
                out['report_id'] = accepted.report_id
            return 200, self._default_headers(), serialize_json(out)

        # Extract Receipt OCR POST /api/meals/{meal_id}/ocr/extract
        m_ocr = re.fullmatch(r'/api/meals/([A-Za-z0-9_-]+)/ocr/extract', path)
        if m_ocr and method == 'POST':
            if not active_cred:
                raise TransportError('invalid_session', 401)
            meal_id = m_ocr.group(1)
            part_id, is_org = authority.authenticate(active_cred, meal_id)
            if not is_org:
                raise TransportError('forbidden', 403)

            ct = environ.get('CONTENT_TYPE', '').split(';')[0].strip().lower()
            if ct not in ('image/jpeg', 'image/png', 'image/webp', 'image/jpg'):
                raise TransportError('invalid_image', 400)

            engine = self.get_ocr_engine()
            try:
                from settletable.ocr import parse_malaysian_receipt, OcrUnavailableError, InvalidImageError, validate_image_payload
                detected_fmt, width, height = validate_image_payload(raw_image_body or b'', expected_mime=ct)
                photo_meta = authority.store_receipt_photo(active_cred, meal_id, raw_image_body or b'', ct, width, height)
                lines = engine.recognize(raw_image_body or b'')
                candidate = parse_malaysian_receipt(lines)
                out = {
                    'ok': True,
                    'candidate': candidate.to_dict(),
                    'photo': photo_meta,
                }
                return 200, self._default_headers(), serialize_json(out)
            except InvalidImageError:
                raise TransportError('invalid_image', 400) from None
            except OcrUnavailableError:
                raise TransportError('ocr_unavailable', 503) from None

        # Upload Receipt Photo POST /api/meals/{meal_id}/receipt/photo
        m_photo_post = re.fullmatch(r'/api/meals/([A-Za-z0-9_-]+)/receipt/photo', path)
        if m_photo_post and method == 'POST':
            if not active_cred:
                raise TransportError('invalid_session', 401)
            meal_id = m_photo_post.group(1)
            part_id, is_org = authority.authenticate(active_cred, meal_id)
            if not is_org:
                raise TransportError('forbidden', 403)

            ct = environ.get('CONTENT_TYPE', '').split(';')[0].strip().lower()
            if ct not in ('image/jpeg', 'image/png', 'image/webp', 'image/jpg'):
                raise TransportError('invalid_image', 400)

            try:
                from settletable.ocr import InvalidImageError, validate_image_payload
                detected_fmt, width, height = validate_image_payload(raw_image_body or b'', expected_mime=ct)
                photo_meta = authority.store_receipt_photo(active_cred, meal_id, raw_image_body or b'', ct, width, height)
                return 200, self._default_headers(), serialize_json({'ok': True, 'photo': photo_meta})
            except InvalidImageError:
                raise TransportError('invalid_image', 400) from None

        # Get Receipt Photo GET /api/meals/{meal_id}/receipt/photo
        m_photo_get = re.fullmatch(r'/api/meals/([A-Za-z0-9_-]+)/receipt/photo', path)
        if m_photo_get and method == 'GET':
            if not active_cred:
                raise TransportError('invalid_session', 401)
            meal_id = m_photo_get.group(1)
            authority.authenticate(active_cred, meal_id)

            img_bytes, meta = authority.get_receipt_photo(active_cred, meal_id)
            ext_map = {'image/jpeg': 'jpg', 'image/jpg': 'jpg', 'image/png': 'png', 'image/webp': 'webp'}
            ext = ext_map.get(meta['content_type'], 'jpg')
            headers = [
                ('Content-Type', meta['content_type']),
                ('Content-Length', str(len(img_bytes))),
                ('Content-Disposition', f'inline; filename="receipt.{ext}"'),
                ('X-Content-Type-Options', 'nosniff'),
                ('Cache-Control', 'private, no-cache, no-store, must-revalidate'),
            ]
            return 200, headers, img_bytes

        # Toggle Receipt Photo Sharing POST /api/meals/{meal_id}/receipt/photo/share
        m_photo_share = re.fullmatch(r'/api/meals/([A-Za-z0-9_-]+)/receipt/photo/share', path)
        if m_photo_share and method == 'POST':
            if not active_cred:
                raise TransportError('invalid_session', 401)
            meal_id = m_photo_share.group(1)
            part_id, is_org = authority.authenticate(active_cred, meal_id)
            if not is_org:
                raise TransportError('forbidden', 403)
            share_val = body_data.get('share')
            if not isinstance(share_val, bool):
                raise TransportError('invalid_input', 400)
            res = authority.set_receipt_photo_sharing(active_cred, meal_id, share_val)
            return 200, self._default_headers(), serialize_json({'ok': True, 'shared': res})

        # Delete Receipt Photo DELETE /api/meals/{meal_id}/receipt/photo
        m_photo_del = re.fullmatch(r'/api/meals/([A-Za-z0-9_-]+)/receipt/photo', path)
        if m_photo_del and method == 'DELETE':
            if not active_cred:
                raise TransportError('invalid_session', 401)
            meal_id = m_photo_del.group(1)
            part_id, is_org = authority.authenticate(active_cred, meal_id)
            if not is_org:
                raise TransportError('forbidden', 403)

            authority.delete_receipt_photo(active_cred, meal_id)
            return 200, self._default_headers(), serialize_json({'ok': True})

        # How to pay me (SPEC payment-details): the caller's own seat only. The seat in
        # the path must match the credential's; it never selects whose details are changed.
        m_pay = re.fullmatch(
            r'/api/meals/([A-Za-z0-9_-]+)/payment-details/([A-Za-z0-9][A-Za-z0-9_.:-]{0,63})', path)
        if m_pay and method in ('POST', 'DELETE'):
            if not active_cred:
                raise TransportError('invalid_session', 401)
            if method == 'DELETE':
                authority.delete_payment_details(active_cred, m_pay.group(1), m_pay.group(2))
                return 200, self._default_headers(), serialize_json({'ok': True})
            if not isinstance(body_data, dict) or set(body_data) != {'label', 'account', 'qr'}:
                raise TransportError('invalid_input', 400)
            # Refuse a dead session before decoding an image for it.
            authority.authenticate(active_cred, m_pay.group(1))
            saved = authority.set_payment_details(
                active_cred, m_pay.group(1), m_pay.group(2), body_data['label'], body_data['account'],
                self._payment_qr(body_data['qr']))
            return 200, self._default_headers(), serialize_json({'ok': True, 'payment_details': saved})

        m_pay_qr = re.fullmatch(
            r'/api/meals/([A-Za-z0-9_-]+)/payment-details/([A-Za-z0-9][A-Za-z0-9_.:-]{0,63})/qr', path)
        if m_pay_qr and method == 'GET':
            if not active_cred:
                raise TransportError('invalid_session', 401)
            return self._private_image(
                'payment-qr', *authority.get_payment_qr(active_cred, m_pay_qr.group(1), m_pay_qr.group(2)))

        # An image the sender attached to a reported reimbursement (SPEC transfer-screenshot)
        m_shot = re.fullmatch(
            r'/api/meals/([A-Za-z0-9_-]+)/transfer-screenshots/([A-Za-z0-9][A-Za-z0-9_.:-]{0,63})', path)
        if m_shot and method in ('GET', 'POST', 'DELETE'):
            if not active_cred:
                raise TransportError('invalid_session', 401)
            if method == 'GET':
                return self._private_image(
                    'transfer-screenshot', *authority.get_transfer_screenshot(active_cred, *m_shot.groups()))
            if method == 'DELETE':
                authority.delete_transfer_screenshot(active_cred, *m_shot.groups())
                return 200, self._default_headers(), serialize_json({'ok': True})
            # Refuse a dead session before decoding an image for it.
            authority.authenticate(active_cred, m_shot.group(1))
            saved = authority.set_transfer_screenshot(active_cred, *m_shot.groups(), self._json_image(body_data))
            return 200, self._default_headers(), serialize_json({'ok': True, 'transfer_screenshot': saved})

        # Check Notion Export Status GET /api/meals/{meal_id}/export/notion
        m_notion_get = re.fullmatch(r'/api/meals/([A-Za-z0-9_-]+)/export/notion', path)
        if m_notion_get and method == 'GET':
            if not active_cred:
                raise TransportError('invalid_session', 401)
            meal_id = m_notion_get.group(1)
            part_id, is_org = authority.authenticate(active_cred, meal_id)
            snap = asdict(authority.snapshot(active_cred, meal_id))
            rev = snap.get('finalized_revision') or snap.get('revision', 0)
            rec = authority.get_notion_export(meal_id, rev)
            if not is_org:
                if rec:
                    return 200, self._default_headers(), serialize_json({
                        'ok': True,
                        'export': {
                            'status': rec['status'],
                            'public_url': rec.get('public_url'),
                        }
                    })
                return 200, self._default_headers(), serialize_json({'ok': True, 'export': {'status': 'not_started'}})
            if rec:
                return 200, self._default_headers(), serialize_json({'ok': True, 'export': rec})
            return 200, self._default_headers(), serialize_json({'ok': True, 'export': {'status': 'not_started'}})

        # Set Notion Public Link POST /api/meals/{meal_id}/export/notion/public-url
        m_notion_pub = re.fullmatch(r'/api/meals/([A-Za-z0-9_-]+)/export/notion/public-url', path)
        if m_notion_pub and method == 'POST':
            if not active_cred:
                raise TransportError('invalid_session', 401)
            meal_id = m_notion_pub.group(1)
            part_id, is_org = authority.authenticate(active_cred, meal_id)
            if not is_org:
                raise TransportError('forbidden', 403)
            pub_url = body_data.get('public_url')
            if pub_url is not None and not isinstance(pub_url, str):
                raise TransportError('invalid_input', 400)
            saved = authority.set_notion_public_url(active_cred, meal_id, pub_url)
            return 200, self._default_headers(), serialize_json({'ok': True, 'public_url': saved})

        # Export Finalized Meal to Notion POST /api/meals/{meal_id}/export/notion
        m_notion = re.fullmatch(r'/api/meals/([A-Za-z0-9_-]+)/export/notion', path)
        if m_notion and method == 'POST':
            if not active_cred:
                raise TransportError('invalid_session', 401)
            meal_id = m_notion.group(1)
            part_id, is_org = authority.authenticate(active_cred, meal_id)
            if not is_org:
                raise TransportError('forbidden', 403)

            snap = asdict(authority.snapshot(active_cred, meal_id))
            if not snap.get('finalized'):
                raise TransportError('meal_not_finalized', 409)

            import os
            token = body_data.get('token') or os.environ.get('SETTLETABLE_NOTION_TOKEN')
            if not token:
                notion_cli = self.get_notion_client()
                if notion_cli.__class__.__name__ == 'MockNotionClient' or os.environ.get('SETTLETABLE_MOCK_NOTION') == '1':
                    token = 'secret_mock_notion_uat_testing_token_12345'

            raw_parent_id = body_data.get('parent_id') or os.environ.get('SETTLETABLE_NOTION_PARENT_ID')
            parent_type = body_data.get('parent_type', 'page_id')

            if not isinstance(token, str) or not (token.startswith('secret_') or token.startswith('ntn_')) or len(token) < 20 or len(token) > 128:
                raise TransportError('invalid_input', 400)
            if not isinstance(raw_parent_id, str):
                raise TransportError('invalid_input', 400)
            from settletable.notion.client import extract_notion_id
            parent_id = extract_notion_id(raw_parent_id)
            if not parent_id:
                raise TransportError('invalid_input', 400)
            if parent_type not in ('page_id', 'database_id'):
                raise TransportError('invalid_input', 400)

            rev = snap.get('finalized_revision') or snap.get('revision', 0)
            calc_digest = snap.get('calculation_digest') or ''
            include_photo = bool(body_data.get('include_receipt_photo'))
            photo_flag = "photo=1" if include_photo else "photo=0"
            export_digest = f"{calc_digest}:{photo_flag}"

            receipt_photo_data = None
            if include_photo:
                try:
                    img_bytes, meta = authority.get_receipt_photo(active_cred, meal_id)
                    receipt_photo_data = (img_bytes, meta['filename'], meta['content_type'])
                except AuthorityError as err:
                    if err.code == 'photo_not_found':
                        raise TransportError('photo_not_found', 404) from None
                    if err.code == 'photo_corrupted':
                        raise TransportError('photo_corrupted', 500) from None
                    raise TransportError(err.code, STATUS_MAP.get(err.code, 500)) from None
                except Exception:
                    raise TransportError('storage_error', 500) from None

            rec = authority.get_notion_export(meal_id, rev)
            existing_page_id = None
            if rec and rec.get('status') == 'completed':
                rec_digest = rec.get('export_digest', '')
                rec_has_photo = rec_digest.endswith(':photo=1')
                if rec_has_photo or not include_photo:
                    out = {
                        'ok': True,
                        'export': {
                            'ok': True,
                            'status': 'already_exported',
                            'page_id': rec['page_id'],
                            'page_url': rec['page_url'],
                            'blocks_created': 0,
                        },
                    }
                    return 200, self._default_headers(), serialize_json(out)
                else:
                    existing_page_id = rec.get('page_id')

            thread_key = (meal_id, rev)
            with self._export_lock:
                active_thread = self._export_threads.get(thread_key)
                if active_thread is not None and active_thread.is_alive():
                    return 202, self._default_headers(), serialize_json({
                        'ok': True,
                        'export': {
                            'ok': True,
                            'status': 'in_progress',
                            'page_id': None,
                            'page_url': None,
                            'message': 'Notion export running asynchronously in background',
                        }
                    })

            if rec and rec.get('status') == 'in_progress':
                elapsed = time.time() - rec.get('exported_at', 0)
                if elapsed < 75.0:
                    return 202, self._default_headers(), serialize_json({
                        'ok': True,
                        'export': {
                            'ok': True,
                            'status': 'in_progress',
                            'page_id': None,
                            'page_url': None,
                        }
                    })

            authority.record_notion_export_in_progress(meal_id, rev, export_digest)

            qs = environ.get('QUERY_STRING', '')
            requested_sync = ('sync=1' in qs) or (environ.get('HTTP_X_SETTLETABLE_SYNC_EXPORT') == '1')
            is_sync = requested_sync and self.allow_sync_export

            from settletable.notion import (
                NotionExportConfig,
                NotionRateLimitError,
                NotionAuthError,
                NotionNotFoundError,
                NotionValidationError,
                NotionError,
                export_finalized_meal,
            )
            from settletable.notion.client import sanitize_notion_error_message

            config = NotionExportConfig(
                token=token,
                parent_id=parent_id.strip(),
                parent_type=parent_type,
                mode=body_data.get('mode', 'compact'),
                include_receipt_photo=include_photo,
                receipt_photo_data=receipt_photo_data,
                existing_page_id=existing_page_id,
            )

            if is_sync:
                try:
                    client = self.get_notion_client()
                    result = export_finalized_meal(client, meal_id, snap, config)
                    if result.ok:
                        authority.record_notion_export_completed(
                            meal_id, rev, result.page_id or '', result.page_url or '', export_digest
                        )
                        out = {'ok': True, 'export': result.to_dict()}
                        return 200, self._default_headers(), serialize_json(out)
                    else:
                        authority.record_notion_export_failed(meal_id, rev, result.error or 'notion_error')
                        return 400, self._default_headers(), serialize_json({'ok': False, 'error': result.error or 'notion_error'})
                except NotionRateLimitError:
                    authority.record_notion_export_failed(meal_id, rev, 'notion_rate_limited')
                    raise TransportError('notion_rate_limited', 429) from None
                except NotionAuthError:
                    authority.record_notion_export_failed(meal_id, rev, 'notion_auth_error')
                    raise TransportError('notion_auth_error', 400) from None
                except NotionNotFoundError as err:
                    clean = sanitize_notion_error_message(str(err))
                    authority.record_notion_export_failed(meal_id, rev, f'page_not_found: {clean}'[:128])
                    raise TransportError('notion_page_not_found', 400) from None
                except NotionValidationError as err:
                    clean = sanitize_notion_error_message(str(err))
                    authority.record_notion_export_failed(meal_id, rev, f'validation_error: {clean}'[:128])
                    raise TransportError('invalid_input', 400) from None
                except NotionError as err:
                    clean = sanitize_notion_error_message(str(err))
                    authority.record_notion_export_failed(meal_id, rev, f'notion_error: {clean}'[:128])
                    raise TransportError('notion_error', 502) from None
                except Exception as err:
                    clean = sanitize_notion_error_message(str(err))
                    authority.record_notion_export_failed(meal_id, rev, f'unexpected_error: {clean}'[:128])
                    raise TransportError('notion_error', 502) from None
            else:
                # Asynchronous delivery: dispatch in background thread, return 202 immediately
                # to prevent WSGI worker thread starvation for live diners.
                # Ephemeral background worker thread (asynchronous execution, not durable queue persistence).
                # Does not survive process termination; uncompleted exports time out cleanly after 75s.
                def _bg_export():
                    bg_auth = self.get_authority()
                    try:
                        cur_rec = bg_auth.get_notion_export(meal_id, rev)
                        if cur_rec and cur_rec.get('status') == 'completed':
                            if cur_rec.get('export_digest') == export_digest:
                                return
                        client = self.get_notion_client()
                        result = export_finalized_meal(client, meal_id, snap, config)
                        if result.ok:
                            bg_auth.record_notion_export_completed(
                                meal_id, rev, result.page_id or '', result.page_url or '', export_digest
                            )
                        else:
                            bg_auth.record_notion_export_failed(meal_id, rev, result.error or 'notion_error')
                    except NotionRateLimitError:
                        bg_auth.record_notion_export_failed(meal_id, rev, 'notion_rate_limited')
                    except NotionAuthError:
                        bg_auth.record_notion_export_failed(meal_id, rev, 'notion_auth_error')
                    except NotionNotFoundError as err:
                        clean = sanitize_notion_error_message(str(err))
                        bg_auth.record_notion_export_failed(meal_id, rev, f'page_not_found: {clean}'[:128])
                    except NotionValidationError as err:
                        clean = sanitize_notion_error_message(str(err))
                        bg_auth.record_notion_export_failed(meal_id, rev, f'validation_error: {clean}'[:128])
                    except NotionError as err:
                        clean = sanitize_notion_error_message(str(err))
                        bg_auth.record_notion_export_failed(meal_id, rev, f'notion_error: {clean}'[:128])
                    except Exception as err:
                        clean = sanitize_notion_error_message(str(err))
                        bg_auth.record_notion_export_failed(meal_id, rev, f'unexpected_error: {clean}'[:128])
                    finally:
                        with self._export_lock:
                            if self._export_threads.get(thread_key) is threading.current_thread():
                                self._export_threads.pop(thread_key, None)
                        self._close_thread_authority()

                with self._export_lock:
                    active_thread = self._export_threads.get(thread_key)
                    if active_thread is not None and active_thread.is_alive():
                        return 202, self._default_headers(), serialize_json({
                            'ok': True,
                            'export': {
                                'ok': True,
                                'status': 'in_progress',
                                'page_id': None,
                                'page_url': None,
                                'message': 'Notion export running asynchronously in background',
                            }
                        })
                    bg_thread = threading.Thread(target=_bg_export, daemon=True)
                    self._export_threads[thread_key] = bg_thread
                    bg_thread.start()
                out = {
                    'ok': True,
                    'export': {
                        'ok': True,
                        'status': 'in_progress',
                        'page_id': None,
                        'page_url': None,
                        'message': 'Notion export running asynchronously in background',
                    }
                }
                return 202, self._default_headers(), serialize_json(out)

        raise TransportError('not_found', 404)

    # --- Accounts (SPEC account-auth-routes) ------------------------------------

    def _payment_event(self, environ, method):
        config = self.webhook_config
        if config is None or method != 'POST':
            raise TransportError('not_found', 404)
        if environ.get('HTTP_TRANSFER_ENCODING'):
            raise TransportError('malformed_request', 400)
        length = environ.get('CONTENT_LENGTH')
        if not length:
            raise TransportError('missing_content_length', 411)
        if not re.fullmatch(r'[0-9]{1,10}', length):
            raise TransportError('malformed_request', 400)
        length = int(length)
        if length > payment_events.MAX_EVENT_BYTES:
            raise TransportError('payload_too_large', 413)
        if not payment_events.acceptable_content_type(environ.get('CONTENT_TYPE', '')):
            raise TransportError('malformed_request', 400)
        body = environ['wsgi.input'].read(length)
        if len(body) != length:
            raise TransportError('malformed_request', 400)
        kid = payment_events.verify_signature(config, environ.get('HTTP_WEBHOOK_SIGNATURE', ''), body, self.clock())
        event = payment_events.parse_event(config, environ.get('HTTP_WEBHOOK_ID'), parse_strict_json(body))
        headers = self._default_headers()
        if event.challenge is not None:
            headers.append(('Webhook-Test-Proof', payment_events.challenge_proof(config, kid, event.challenge)))
        else:
            payment_events.store_event(self.get_authority(), event, body)
        return 200, headers, serialize_json({'ok': True})

    def _dispatch_accounts(self, authority, environ, method, path, body_data, account_token, oauth_value,
                           account_cred, guest_cred, used_cookie):
        """Handle /api/auth/* and associate-account, or return None for any other route."""
        if path == '/api/auth/session' and method == 'GET':
            out = {'ok': True, 'signed_in': False, 'google_enabled': self.google_client is not None}
            headers = self._default_headers()
            if account_token:
                info = self._account_info(authority, account_token)
                if info is None:
                    headers.append(('Set-Cookie', accounts.clear_account_cookie()))
                else:
                    out['signed_in'] = True
                    out['account'] = info
            return 200, headers, serialize_json(out)

        if path == '/api/auth/register' and method == 'POST':
            limited = self._account_rate_limit('register', environ)
            if limited:
                return limited
            email, password, display_name = self._account_fields(body_data, ('email', 'password', 'display_name'))
            limited = self._scrypt_budget()
            if limited:
                return limited
            grant = authority.register_password_account(email, password, display_name,
                                                        device_label=self._device_label(environ))
            return self._signed_in(authority, grant, account_token, 201)

        if path == '/api/auth/login' and method == 'POST':
            limited = self._account_rate_limit('login', environ)
            if limited:
                return limited
            email, password = self._account_fields(body_data, ('email', 'password'))
            limited = self._scrypt_budget()
            if limited:
                return limited
            grant = authority.sign_in_with_password(email, password, device_label=self._device_label(environ))
            return self._signed_in(authority, grant, account_token, 200)

        if path == '/api/auth/logout' and method == 'POST':
            self._account_fields(body_data, ())
            if account_token:
                self._revoke_quietly(authority, account_token)
            headers = self._default_headers()
            headers.append(('Set-Cookie', accounts.clear_account_cookie()))
            return 200, headers, serialize_json({'ok': True, 'signed_in': False})

        if path == '/api/auth/logout-all' and method == 'POST':
            self._account_fields(body_data, ())
            if not account_token:
                raise TransportError('invalid_session', 401)
            try:
                revoked = authority.revoke_all_account_sessions(AccountCredential(account_token))
            except AuthorityError as error:
                if error.code not in ('invalid_session', 'invalid_input'):
                    raise
                status, headers, body = self._format_error('invalid_session', 401)
                headers.append(('Set-Cookie', accounts.clear_account_cookie()))
                return status, headers, body
            headers = self._default_headers()
            headers.append(('Set-Cookie', accounts.clear_account_cookie()))
            return 200, headers, serialize_json({'ok': True, 'signed_in': False, 'revoked': revoked})

        if path == '/api/auth/sessions' and method == 'GET':
            # SPEC phase4 §5.2: the account comes only from the cookie's session (D2), and
            # entries carry no verifier, token or id (D1).
            sessions, denied = self._account_or_401(account_token, authority.list_account_sessions)
            if denied:
                return denied
            out = {'ok': True, 'sessions': [{
                'current': s.current, 'device': s.device, 'created_at': s.created_at,
                'last_active_at': s.last_active_at, 'expires_at': s.expires_at} for s in sessions]}
            return 200, self._default_headers(), serialize_json(out)

        if path == '/api/auth/logout-others' and method == 'POST':
            self._account_fields(body_data, ())
            revoked, denied = self._account_or_401(account_token, authority.revoke_other_account_sessions)
            if denied:
                return denied
            return 200, self._default_headers(), serialize_json({'ok': True, 'revoked': revoked})

        if path == '/api/auth/password' and method == 'POST':
            limited = self._account_rate_limit('password', environ)
            if limited:
                return limited
            current, new = self._account_fields(body_data, ('current_password', 'new_password'))
            if not account_token or self._valid_account(authority, AccountCredential(account_token)) is None:
                # Checked before charging the shared hashing budget, so dead or junk
                # cookies cannot drain it without any hash being run.
                raise TransportError('invalid_session', 401)
            limited = self._scrypt_budget()
            if limited:
                return limited
            authority.change_password(AccountCredential(account_token), current, new)
            return 200, self._default_headers(), serialize_json({'ok': True})

        if path == '/api/auth/password-reset/request' and method == 'POST' and self.mailer is not None:
            limited = self._account_rate_limit('reset_request', environ)
            if limited:
                return limited
            email, = self._account_fields(body_data, ('email',))
            try:
                email = identity.normalize_email(email)
            except identity.IdentityError as error:
                raise TransportError(error.code, 400) from None
            # SPEC password-reset R1: nothing here depends on whether the account exists.
            if not self.mail_worker.submit(lambda: self._send_reset_link(email)):
                raise TransportError('busy', 503)
            return 200, self._default_headers(), serialize_json({'ok': True})

        if path == '/api/auth/password-reset/complete' and method == 'POST' and self.mailer is not None:
            limited = self._account_rate_limit('reset_complete', environ)
            if limited:
                return limited
            token, new = self._account_fields(body_data, ('token', 'new_password'))
            authority.check_password_reset(token)
            limited = self._scrypt_budget()
            if limited:
                return limited
            email = authority.complete_password_reset(token, new)
            # Best effort: the password has changed whether or not the notice goes out.
            self.mail_worker.submit(lambda: self.mail_worker.send(
                self.mailer, email, *password_changed_email(self.server_origin)))
            return 200, self._default_headers(), serialize_json({'ok': True})

        if path == '/api/auth/google/start' and method == 'GET':
            if self.google_client is None:
                return self._signin_error_redirect('google_unavailable')
            if self._account_rate_limit('google_start', environ):
                return self._signin_error_redirect('rate_limited')
            oauth_request = accounts.OAuthRequest.new(self.clock())
            return self._redirect(self.google_client.authorization_url(oauth_request),
                                  [accounts.oauth_cookie(oauth_request.cookie_value(self._oauth_key))])

        if path == accounts.CALLBACK_PATH and method == 'GET':
            return self._google_callback(authority, environ, account_token, oauth_value)

        if path == '/api/my-meals' and method == 'GET':
            # SPEC my-meals §3.1: the account comes only from the cookie's session; nothing
            # in the request names an account or a meal. Bearer requests never get here
            # with a token (they stay guest-only), so they are 401 too.
            if not account_token:
                raise TransportError('invalid_session', 401)
            try:
                listing = authority.list_account_meals(AccountCredential(account_token))
            except AuthorityError as error:
                if error.code not in ('invalid_session', 'invalid_input'):
                    raise
                status, headers, body = self._format_error('invalid_session', 401)
                headers.append(('Set-Cookie', accounts.clear_account_cookie()))
                return status, headers, body
            out = {'ok': True, 'truncated': listing.truncated, 'meals': [asdict(m) for m in listing.meals]}
            return 200, self._default_headers(), serialize_json(out)

        # SPEC recent-diners §4: names only, and the account comes only from the cookie's session.
        if path == '/api/recent-diners' and method == 'GET':
            return self._recent_diners(account_token, authority.list_recent_diners)

        if path in ('/api/recent-diners/hide', '/api/recent-diners/unhide') and method == 'POST':
            name, = self._account_fields(body_data, ('name',))
            diner_key(name)  # refused here with a 400: below, invalid input would look like a dead session
            return self._recent_diners(account_token, lambda credential: authority.set_diner_hidden(
                credential, name, path.endswith('/hide')))

        m_assoc = _ASSOCIATE_ROUTE.fullmatch(path)
        if m_assoc and method == 'POST':
            self._account_fields(body_data, ())
            limited = self._account_rate_limit('associate', environ)
            if limited:
                return limited
            if account_cred is None or not guest_cred:
                raise TransportError('invalid_session', 401)
            meal_id = m_assoc.group(1)
            participant_id, is_organizer = authority.bind_meal_membership(account_cred, guest_cred, meal_id)
            headers = self._default_headers()
            if used_cookie:
                # The account now carries this seat, so the guest cookie is redundant.
                headers.append(('Set-Cookie', 'settletable_session=; HttpOnly; Secure; SameSite=Strict; Path=/; Max-Age=0; Expires=Thu, 01 Jan 1970 00:00:00 GMT'))
            out = {'ok': True, 'meal_id': meal_id, 'participant_id': participant_id, 'is_organizer': is_organizer}
            return 200, headers, serialize_json(out)
        return None

    def _recent_diners(self, account_token, call):
        diners, denied = self._account_or_401(account_token, call)
        if denied:
            return denied
        return 200, self._default_headers(), serialize_json({'ok': True, **asdict(diners)})

    def _google_callback(self, authority, environ, account_token, oauth_value):
        clear = [accounts.clear_oauth_cookie()]
        if self.google_client is None:
            return self._signin_error_redirect('google_unavailable', clear)
        if self._account_rate_limit('google_callback', environ):
            return self._signin_error_redirect('rate_limited', clear)
        try:
            params = parse_qs(environ.get('QUERY_STRING', ''), keep_blank_values=True, max_num_fields=10)
        except ValueError:
            return self._signin_error_redirect('google_state_mismatch', clear)
        if any(len(v) != 1 for v in params.values()):
            return self._signin_error_redirect('google_state_mismatch', clear)
        query = {k: v[0] for k, v in params.items()}
        now = self.clock()
        pending = accounts.OAuthRequest.parse(oauth_value, now, self._oauth_key)
        state = query.get('state', '')
        if (pending is None or not isinstance(state, str) or not state.isascii()
                or not hmac.compare_digest(state.encode('ascii'), pending.state.encode('ascii'))
                or not self._consume_oauth_state(pending, now)):
            return self._signin_error_redirect('google_state_mismatch', clear)
        if 'error' in query:
            self._audit_signin_failure(authority, 'google_cancelled')
            return self._signin_error_redirect('google_cancelled', clear)
        try:
            claims = self.google_client.exchange(query.get('code'), pending)
        except accounts.OidcError as error:
            self._audit_signin_failure(authority, error.code)
            return self._signin_error_redirect(error.code, clear)
        email, email_verified = claims['email'], claims['email_verified']
        try:
            email = identity.normalize_email(email) if email is not None else None
        except identity.IdentityError:
            # An address we cannot store is dropped, not fatal: the account still signs in.
            email, email_verified = None, False
        try:
            grant = authority.sign_in_with_verified_identity(
                'google', claims['sub'], email=email, email_verified=email_verified,
                display_name=claims['name'], device_label=self._device_label(environ))
        except AuthorityError:
            self._audit_signin_failure(authority, 'signin_failed')
            return self._signin_error_redirect('signin_failed', clear)
        if account_token:
            self._revoke_quietly(authority, account_token, audit=False)
        cookies = clear + [accounts.account_cookie(grant.token, self._account_cookie_age(grant))]
        return self._redirect('/', cookies)

    def _consume_oauth_state(self, pending, now):
        """Each pending sign-in completes at most once in this process (replay guard)."""
        with self._used_oauth_lock:
            for state, expiry in list(self._used_oauth_states.items()):
                if expiry <= now:
                    del self._used_oauth_states[state]
            if pending.state in self._used_oauth_states:
                return False
            while len(self._used_oauth_states) >= 10000:
                # Only server-signed states get here (bounded by the start limiter); evict the oldest.
                del self._used_oauth_states[next(iter(self._used_oauth_states))]
            self._used_oauth_states[pending.state] = pending.issued + accounts.OAUTH_COOKIE_TTL + accounts.CLOCK_LEEWAY
            return True

    def _resolve_meal_credential(self, authority, meal_id, guest_cred, account_cred):
        """Pick the credential a meal route acts as (SPEC account-auth-routes §6)."""
        account_seat = self._seat(authority, account_cred, meal_id)
        if account_seat is None:
            return guest_cred
        if not guest_cred:
            return account_cred
        guest_seat = self._seat(authority, guest_cred, meal_id)
        if guest_seat is None or guest_seat == account_seat:
            return account_cred
        # Never switch actors silently.
        raise TransportError('conflicting_credentials', 409)

    @staticmethod
    def _seat(authority, credential, meal_id):
        try:
            return authority.authenticate(credential, meal_id)[0]
        except AuthorityError as error:
            if error.code in ('invalid_session', 'invalid_input'):
                return None
            raise

    @staticmethod
    def _valid_account(authority, account_cred):
        """The account credential when it is currently valid, else None."""
        if account_cred is None:
            return None
        try:
            authority.authenticate_account(account_cred)
        except AuthorityError as error:
            if error.code in ('invalid_session', 'invalid_input'):
                return None
            raise
        return account_cred

    @staticmethod
    def _guest_cookie(credential, session_ttl, linked_to_account):
        """Set-Cookie for a newly issued guest seat (SPEC account-login-ui §7).

        When the seat was just linked to the signed-in account, the guest cookie is cleared
        instead: a redundant copy would keep the meal open on this browser after the person
        signs out of the account. The credential itself is unchanged and still valid."""
        if linked_to_account:
            return ('Set-Cookie', _CLEAR_GUEST_COOKIE)
        return ('Set-Cookie', f'settletable_session={credential}; HttpOnly; Secure; SameSite=Strict; '
                              f'Path=/; Max-Age={session_ttl}')

    @staticmethod
    def _link_new_seat(authority, account_cred, guest_credential, meal_id):
        """Bind a just-issued guest seat to the signed-in account (SPEC §7).

        A failed link never undoes the redemption: the guest cookie is then kept as the
        fallback (on success the caller clears it, see _guest_cookie).
        Requests without an account cookie get no extra fields."""
        if account_cred is None:
            return {}
        try:
            authority.bind_meal_membership(account_cred, guest_credential, meal_id)
        except AuthorityError as error:
            return {'account_linked': False, 'account_link_error': error.code}
        return {'account_linked': True}

    @staticmethod
    def _account_info(authority, account_token):
        try:
            info = authority.authenticate_account(AccountCredential(account_token))
        except AuthorityError as error:
            if error.code in ('invalid_session', 'invalid_input'):
                return None
            raise
        return {
            'display_name': info.display_name,
            'email': info.email,
            'email_verified': info.email_verified,
            'providers': list(info.providers),
        }

    def _signed_in(self, authority, grant, previous_token, status):
        # A fresh token on every sign-in; the one presented before is revoked (no fixation).
        if previous_token:
            self._revoke_quietly(authority, previous_token, audit=False)
        headers = self._default_headers()
        headers.append(('Set-Cookie', accounts.account_cookie(grant.token, self._account_cookie_age(grant))))
        out = {'ok': True, 'signed_in': True, 'created': bool(grant.created),
               'account': self._account_info(authority, grant.token)}
        return status, headers, serialize_json(out)

    def _account_cookie_age(self, grant):
        return max(1, int(grant.expires - self.clock()))

    @staticmethod
    def _revoke_quietly(authority, token, *, audit=True):
        # audit=False only for a token replaced by a fresh sign-in, which is not a
        # sign-out (SPEC phase4 §3.2).
        try:
            authority.revoke_account_session(AccountCredential(token), audit=audit)
        except AuthorityError:
            pass

    def _send_reset_link(self, email):
        """Mail worker job (SPEC password-reset R1, R7)."""
        authority = Authority(self.db_path, clock=self.clock, storage_dir=self.storage_dir,
                              password_hasher=self.password_hasher)
        try:
            grant = self.mail_worker.retry_busy(lambda: authority.begin_password_reset(email))
        finally:
            authority.close()
        if grant is not None:
            self.mail_worker.send(self.mailer, grant.email, *reset_link_email(
                self.server_origin, grant.token, PASSWORD_RESET_TTL // 60))

    def _account_or_401(self, account_token, call):
        """``(call(AccountCredential), None)``, or ``(None, 401 response)`` clearing a dead cookie."""
        if not account_token:
            raise TransportError('invalid_session', 401)
        try:
            return call(AccountCredential(account_token)), None
        except AuthorityError as error:
            if error.code not in ('invalid_session', 'invalid_input'):
                raise
        status, headers, body = self._format_error('invalid_session', 401)
        headers.append(('Set-Cookie', accounts.clear_account_cookie()))
        return None, (status, headers, body)

    @staticmethod
    def _device_label(environ):
        return identity.device_label(environ.get('HTTP_USER_AGENT'))

    @staticmethod
    def _audit_signin_failure(authority, code):
        """Best effort (SPEC phase4 A1): recording never changes the sign-in redirect."""
        if code not in ('google_cancelled', 'google_exchange_failed', 'google_token_invalid', 'signin_failed'):
            return
        try:
            authority.record_signin_failure(code)
        except AuthorityError:
            pass

    @staticmethod
    def _account_fields(body_data, keys):
        if type(body_data) is not dict or set(body_data) != set(keys):
            raise TransportError('invalid_input', 400)
        values = tuple(body_data[k] for k in keys)
        if any(type(v) is not str for v in values):
            raise TransportError('invalid_input', 400)
        return values

    def _shown_simulation(self, authority, result):
        """Status code and simulation as shown, with stored callbacks when they are configured."""
        if self.webhook_config is not None:
            result = payment_events.with_events(authority, result, self.webhook_config)
        return 202 if result['state'] in ('PENDING', 'REQUEST_UNKNOWN') else 200, result

    def _account_rate_limit(self, bucket, environ):
        return self._limited(self.account_limiter.hit(bucket, accounts.limiter_key(extract_client_ip(environ))))

    def _scrypt_budget(self):
        """The shared, all-client budget, charged only once a request is about to hash."""
        return self._limited(self.account_limiter.hit('scrypt_global', accounts.GLOBAL_KEY))

    def _limited(self, retry_after):
        return self._refused_for_now('rate_limit_exceeded', retry_after) if retry_after else None

    def _refused_for_now(self, code, retry_after):
        headers = self._default_headers()
        headers.append(('Retry-After', str(retry_after)))
        return STATUS_MAP[code], headers, serialize_json({'ok': False, 'error': code, 'detail': None,
                                                          'retry_after': retry_after})

    def _signin_error_redirect(self, code, cookies=()):
        if code not in accounts.REDIRECT_ERRORS:
            raise ValueError('unknown sign-in error code')
        return self._redirect(f'/#/signin?error={code}', cookies)

    @staticmethod
    def _redirect(location, cookies=()):
        headers = [
            ('Location', location),
            ('Cache-Control', 'no-store'),
            ('X-Content-Type-Options', 'nosniff'),
            ('Referrer-Policy', 'no-referrer'),
            ('Content-Length', '0'),
        ]
        headers.extend(('Set-Cookie', c) for c in cookies)
        return 302, headers, b''

    def _default_headers(self):
        return [
            ('Content-Type', 'application/json; charset=utf-8'),
            ('Cache-Control', 'no-store'),
            ('X-Content-Type-Options', 'nosniff'),
            ('Referrer-Policy', 'no-referrer'),
        ]

    @staticmethod
    def _payment_qr(value):
        """The ``qr`` field as ``Authority.set_payment_details`` takes it."""
        if value is None or value == 'keep':
            return value
        return SettleTableApp._json_image(value)

    @staticmethod
    def _private_image(name, image, content_type):
        ext = {'image/png': 'png', 'image/jpeg': 'jpg', 'image/webp': 'webp'}[content_type]
        return 200, [
            ('Content-Type', content_type),
            ('Content-Length', str(len(image))),
            ('Content-Disposition', f'inline; filename="{name}.{ext}"'),
            ('X-Content-Type-Options', 'nosniff'),
            ('Cache-Control', 'private, no-cache, no-store, must-revalidate'),
        ], image

    @staticmethod
    def _json_image(value):
        """``{"content_type", "data"}`` with base64 data as checked ``(bytes, content type)``."""
        if not isinstance(value, dict) or set(value) != {'content_type', 'data'} \
                or not all(isinstance(v, str) for v in value.values()):
            raise TransportError('invalid_input', 400)
        from settletable.ocr import InvalidImageError, validate_image_payload
        if value['content_type'] not in ('image/png', 'image/jpeg', 'image/webp'):
            raise TransportError('invalid_image', 400)
        try:
            image = base64.b64decode(value['data'], validate=True)
            validate_image_payload(image, expected_mime=value['content_type'])
        except (ValueError, InvalidImageError):
            raise TransportError('invalid_image', 400) from None
        return image, value['content_type']

    @staticmethod
    def _parse_quantity(qty, *, allow_none=False):
        if qty is None:
            if allow_none:
                return None
            raise TransportError('invalid_input', 400)
        if isinstance(qty, list) and len(qty) == 2:
            num, den = qty[0], qty[1]
            if type(num) is not int or type(den) is not int or num <= 0 or den <= 0:
                raise TransportError('invalid_input', 400)
            try:
                return Fraction(num, den)
            except (ValueError, ZeroDivisionError):
                raise TransportError('invalid_input', 400)
        if type(qty) is int:
            if qty <= 0:
                raise TransportError('invalid_input', 400)
            return qty
        if isinstance(qty, Fraction):
            if type(qty.numerator) is not int or type(qty.denominator) is not int or qty <= 0:
                raise TransportError('invalid_input', 400)
            return qty
        raise TransportError('invalid_input', 400)

    def _build_command(self, data, *, legacy_scope=False):
        if not isinstance(data, dict):
            raise TransportError('invalid_input', 400)
        # Actor/organizer spoofing defense: callers cannot provide actor/organizer
        if 'actor' in data or 'organizer' in data:
            raise TransportError('invalid_input', 400)

        kind = data.get('kind')
        cmd_id = data.get('command_id')
        if not kind or not cmd_id:
            raise TransportError('invalid_input', 400)

        separate = data.get('separate_payment', False)
        if type(separate) is not bool:
            raise TransportError('invalid_input', 400)

        try:
            if kind == 'ReplaceReceipt':
                rcpt_data = data.get('receipt')
                if not isinstance(rcpt_data, dict):
                    raise TransportError('invalid_input', 400)
                raw_items = rcpt_data.get('items', [])
                raw_adjustments = rcpt_data.get('adjustments', [])
                items = []
                for item in raw_items:
                    qty = self._parse_quantity(item.get('quantity', 1))
                    items.append(ReceiptItem(item['id'], item['label'], qty, item.get('line_sen')))
                item_id_set = {item.id for item in items}
                adjustments = []
                for idx, adj in enumerate(raw_adjustments, start=1):
                    mode = adj.get('scope_mode')
                    if mode not in (None, 'all_items', 'fixed_items'):
                        raise TransportError('invalid_input', 400)
                    raw_eligible = adj.get('eligible_item_ids')
                    if mode == 'fixed_items' and not isinstance(raw_eligible, list):
                        raise TransportError('invalid_input', 400)
                    if mode == 'all_items' or raw_eligible is None:
                        eligible = tuple(item.id for item in items)
                    elif legacy_scope:
                        if not raw_eligible:
                            raw_eligible = ()
                        if not isinstance(raw_eligible, (list, tuple, str, dict)):
                            raise TransportError('invalid_input', 400)
                        eligible = tuple(eid for eid in raw_eligible if isinstance(eid, str) and eid in item_id_set)
                        if not eligible:
                            eligible = tuple(item.id for item in items)
                    else:
                        eligible = tuple(raw_eligible)
                    adj_id = adj.get('id') or f"adj-{idx}"
                    label = adj.get('label') or adj.get('kind') or f"Adjustment {idx}"
                    rationale = adj.get('rationale')
                    if not rationale or not str(rationale).strip():
                        rationale = f"{label} adjustment"
                    else:
                        rationale = str(rationale).strip()
                    adjustments.append(ReceiptAdjustment(
                        id=str(adj_id),
                        label=str(label),
                        kind=adj['kind'],
                        amount_sen=adj.get('amount_sen'),
                        eligible_item_ids=eligible,
                        rationale=rationale,
                        scope_mode=mode,
                    ))
                receipt = Receipt(
                    items=tuple(items),
                    subtotal_sen=rcpt_data.get('subtotal_sen'),
                    total_sen=rcpt_data.get('total_sen'),
                    adjustments=tuple(adjustments),
                    included_tax_sen=rcpt_data.get('included_tax_sen', 0),
                )
                return ReplaceReceipt(
                    command_id=cmd_id,
                    expected_revision=data.get('expected_revision', 0),
                    expected_financial_revision=data.get('expected_financial_revision', 0),
                    receipt=receipt,
                )
            elif kind == 'SetOwnQuantity':
                qty = self._parse_quantity(data.get('quantity'), allow_none=True)
                return SetOwnQuantity(
                    command_id=cmd_id,
                    item_id=data.get('item_id'),
                    quantity=qty,
                    expected_item_revision=data.get('expected_item_revision'),
                    expected_financial_revision=data.get('expected_financial_revision'),
                )
            elif kind == 'AssignParticipantQuantity':
                qty = self._parse_quantity(data.get('quantity'), allow_none=True)
                part_id = data.get('participant_id')
                if not part_id or not isinstance(part_id, str):
                    raise TransportError('invalid_input', 400)
                return AssignParticipantQuantity(
                    command_id=cmd_id,
                    participant_id=part_id,
                    item_id=data.get('item_id'),
                    quantity=qty,
                    expected_item_revision=data.get('expected_item_revision'),
                    expected_financial_revision=data.get('expected_financial_revision'),
                )
            elif kind == 'SetItemAllocations':
                item_id = data.get('item_id')
                if not item_id or not isinstance(item_id, str):
                    raise TransportError('invalid_input', 400)
                raw_allocs = data.get('allocations')
                if not isinstance(raw_allocs, (list, tuple)):
                    raise TransportError('invalid_input', 400)
                allocs = []
                for entry in raw_allocs:
                    if isinstance(entry, AllocationSpec):
                        qty = self._parse_quantity(entry.quantity, allow_none=False)
                        allocs.append(AllocationSpec(participant_id=entry.participant_id, quantity=qty))
                        continue
                    if not isinstance(entry, dict):
                        raise TransportError('invalid_input', 400)
                    part_id = entry.get('participant_id')
                    if not part_id or not isinstance(part_id, str):
                        raise TransportError('invalid_input', 400)
                    qty = self._parse_quantity(entry.get('quantity'), allow_none=False)
                    allocs.append(AllocationSpec(participant_id=part_id, quantity=qty))
                return SetItemAllocations(
                    command_id=cmd_id,
                    item_id=item_id,
                    allocations=tuple(allocs),
                    expected_item_revision=data.get('expected_item_revision'),
                    expected_financial_revision=data.get('expected_financial_revision'),
                )
            elif kind == 'ReviewReceipt':
                return ReviewReceipt(
                    command_id=cmd_id,
                    expected_revision=data.get('expected_revision'),
                    expected_financial_revision=data.get('expected_financial_revision'),
                    receipt_digest=data.get('receipt_digest'),
                )
            elif kind == 'Finalize':
                return Finalize(
                    command_id=cmd_id,
                    expected_revision=data.get('expected_revision'),
                    expected_financial_revision=data.get('expected_financial_revision'),
                )
            elif kind == 'RevokeInvitation':
                return RevokeInvitation(
                    command_id=cmd_id,
                    expected_revision=data.get('expected_revision'),
                    participant_id=data.get('participant_id'),
                )
            elif kind == 'RevokeSession':
                return RevokeSession(
                    command_id=cmd_id,
                    expected_revision=data.get('expected_revision'),
                    participant_id=data.get('participant_id'),
                )
            elif kind == 'RevokeMembership':
                return RevokeMembership(
                    command_id=cmd_id,
                    expected_revision=data.get('expected_revision'),
                    participant_id=data.get('participant_id'),
                )
            elif kind == 'RecordContribution':
                expected_rev = data.get('expected_revision')
                part_id = data.get('participant_id')
                amount_sen = data.get('amount_sen')
                method = data.get('payment_method')
                if expected_rev is None or not isinstance(expected_rev, int) or expected_rev < 0:
                    raise TransportError('invalid_input', 400)
                if not part_id or not isinstance(part_id, str):
                    raise TransportError('invalid_input', 400)
                if not isinstance(amount_sen, int) or amount_sen < 1 or amount_sen > 1_000_000_000:
                    raise TransportError('invalid_input', 400)
                if method is not None and method not in ('cash', 'card', 'ewallet', 'bank_transfer', 'other'):
                    raise TransportError('invalid_input', 400)
                return RecordContribution(
                    command_id=cmd_id,
                    expected_revision=expected_rev,
                    participant_id=part_id,
                    amount_sen=amount_sen,
                    payment_method=method,
                    separate_payment=separate,
                )
            elif kind == 'ReverseContribution':
                expected_rev = data.get('expected_revision')
                contrib_id = data.get('contribution_id')
                reason = data.get('reason')
                if expected_rev is None or not isinstance(expected_rev, int) or expected_rev < 0:
                    raise TransportError('invalid_input', 400)
                if not contrib_id or not isinstance(contrib_id, str):
                    raise TransportError('invalid_input', 400)
                if reason is not None and (not isinstance(reason, str) or len(reason) > 200):
                    raise TransportError('invalid_input', 400)
                return ReverseContribution(
                    command_id=cmd_id,
                    expected_revision=expected_rev,
                    contribution_id=contrib_id,
                    reason=reason,
                )
            elif kind == 'RecordTransfer':
                expected_rev = data.get('expected_revision')
                sender_id = data.get('sender_id')
                receiver_id = data.get('receiver_id')
                amount_sen = data.get('amount_sen')
                note = data.get('note')
                if expected_rev is None or not isinstance(expected_rev, int) or expected_rev < 0:
                    raise TransportError('invalid_input', 400)
                if not sender_id or not isinstance(sender_id, str):
                    raise TransportError('invalid_input', 400)
                if not receiver_id or not isinstance(receiver_id, str):
                    raise TransportError('invalid_input', 400)
                if sender_id == receiver_id:
                    raise TransportError('self_transfer_prohibited', 400)
                if not isinstance(amount_sen, int) or amount_sen < 1 or amount_sen > 1_000_000_000:
                    raise TransportError('invalid_input', 400)
                if note is not None and (not isinstance(note, str) or len(note) > 200):
                    raise TransportError('invalid_input', 400)
                return RecordTransfer(
                    command_id=cmd_id,
                    expected_revision=expected_rev,
                    sender_id=sender_id,
                    receiver_id=receiver_id,
                    amount_sen=amount_sen,
                    note=note,
                    separate_payment=separate,
                )
            elif kind == 'ReverseTransfer':
                expected_rev = data.get('expected_revision')
                transfer_id = data.get('transfer_id')
                reason = data.get('reason')
                if expected_rev is None or not isinstance(expected_rev, int) or expected_rev < 0:
                    raise TransportError('invalid_input', 400)
                if not transfer_id or not isinstance(transfer_id, str):
                    raise TransportError('invalid_input', 400)
                if reason is not None and (not isinstance(reason, str) or len(reason) > 200):
                    raise TransportError('invalid_input', 400)
                return ReverseTransfer(
                    command_id=cmd_id,
                    expected_revision=expected_rev,
                    transfer_id=transfer_id,
                    reason=reason,
                )
            elif kind == 'ReportContribution':
                expected_rev = data.get('expected_revision')
                part_id = data.get('participant_id')
                amount_sen = data.get('amount_sen')
                method = data.get('payment_method')
                if expected_rev is None or not isinstance(expected_rev, int) or expected_rev < 0:
                    raise TransportError('invalid_input', 400)
                if not part_id or not isinstance(part_id, str):
                    raise TransportError('invalid_input', 400)
                if not isinstance(amount_sen, int) or amount_sen < 1 or amount_sen > 1_000_000_000:
                    raise TransportError('invalid_input', 400)
                if method is not None and method not in ('cash', 'card', 'ewallet', 'bank_transfer', 'other'):
                    raise TransportError('invalid_input', 400)
                return ReportContribution(
                    command_id=cmd_id,
                    expected_revision=expected_rev,
                    participant_id=part_id,
                    amount_sen=amount_sen,
                    payment_method=method,
                )
            elif kind == 'ConfirmContribution':
                expected_rev = data.get('expected_revision')
                report_id = data.get('report_id')
                if expected_rev is None or not isinstance(expected_rev, int) or expected_rev < 0:
                    raise TransportError('invalid_input', 400)
                if not report_id or not isinstance(report_id, str):
                    raise TransportError('invalid_input', 400)
                return ConfirmContribution(
                    command_id=cmd_id,
                    expected_revision=expected_rev,
                    report_id=report_id,
                    separate_payment=separate,
                )
            elif kind == 'DeclineContribution':
                expected_rev = data.get('expected_revision')
                report_id = data.get('report_id')
                reason = data.get('reason')
                if expected_rev is None or not isinstance(expected_rev, int) or expected_rev < 0:
                    raise TransportError('invalid_input', 400)
                if not report_id or not isinstance(report_id, str):
                    raise TransportError('invalid_input', 400)
                if reason is not None and (not isinstance(reason, str) or len(reason) > 200):
                    raise TransportError('invalid_input', 400)
                return DeclineContribution(
                    command_id=cmd_id,
                    expected_revision=expected_rev,
                    report_id=report_id,
                    reason=reason,
                )
            elif kind == 'CancelContribution':
                expected_rev = data.get('expected_revision')
                report_id = data.get('report_id')
                if expected_rev is None or not isinstance(expected_rev, int) or expected_rev < 0:
                    raise TransportError('invalid_input', 400)
                if not report_id or not isinstance(report_id, str):
                    raise TransportError('invalid_input', 400)
                return CancelContribution(
                    command_id=cmd_id,
                    expected_revision=expected_rev,
                    report_id=report_id,
                )
            elif kind == 'ReportTransfer':
                expected_rev = data.get('expected_revision')
                sender_id = data.get('sender_id')
                receiver_id = data.get('receiver_id')
                amount_sen = data.get('amount_sen')
                note = data.get('note')
                if expected_rev is None or not isinstance(expected_rev, int) or expected_rev < 0:
                    raise TransportError('invalid_input', 400)
                if not sender_id or not isinstance(sender_id, str):
                    raise TransportError('invalid_input', 400)
                if not receiver_id or not isinstance(receiver_id, str):
                    raise TransportError('invalid_input', 400)
                if sender_id == receiver_id:
                    raise TransportError('self_transfer_prohibited', 400)
                if not isinstance(amount_sen, int) or amount_sen < 1 or amount_sen > 1_000_000_000:
                    raise TransportError('invalid_input', 400)
                if note is not None and (not isinstance(note, str) or len(note) > 200):
                    raise TransportError('invalid_input', 400)
                return ReportTransfer(
                    command_id=cmd_id,
                    expected_revision=expected_rev,
                    sender_id=sender_id,
                    receiver_id=receiver_id,
                    amount_sen=amount_sen,
                    note=note,
                )
            elif kind == 'ConfirmTransfer':
                expected_rev = data.get('expected_revision')
                report_id = data.get('report_id')
                if expected_rev is None or not isinstance(expected_rev, int) or expected_rev < 0:
                    raise TransportError('invalid_input', 400)
                if not report_id or not isinstance(report_id, str):
                    raise TransportError('invalid_input', 400)
                return ConfirmTransfer(
                    command_id=cmd_id,
                    expected_revision=expected_rev,
                    report_id=report_id,
                    separate_payment=separate,
                )
            elif kind == 'DeclineTransfer':
                expected_rev = data.get('expected_revision')
                report_id = data.get('report_id')
                reason = data.get('reason')
                if expected_rev is None or not isinstance(expected_rev, int) or expected_rev < 0:
                    raise TransportError('invalid_input', 400)
                if not report_id or not isinstance(report_id, str):
                    raise TransportError('invalid_input', 400)
                if reason is not None and (not isinstance(reason, str) or len(reason) > 200):
                    raise TransportError('invalid_input', 400)
                return DeclineTransfer(
                    command_id=cmd_id,
                    expected_revision=expected_rev,
                    report_id=report_id,
                    reason=reason,
                )
            elif kind == 'CancelTransfer':
                expected_rev = data.get('expected_revision')
                report_id = data.get('report_id')
                if expected_rev is None or not isinstance(expected_rev, int) or expected_rev < 0:
                    raise TransportError('invalid_input', 400)
                if not report_id or not isinstance(report_id, str):
                    raise TransportError('invalid_input', 400)
                return CancelTransfer(
                    command_id=cmd_id,
                    expected_revision=expected_rev,
                    report_id=report_id,
                )
            else:
                raise TransportError('invalid_command_kind', 400)
        except (KeyError, TypeError):
            raise TransportError('invalid_input', 400)
