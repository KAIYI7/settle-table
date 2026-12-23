"""Outgoing account email over SMTP (SPEC .scratch/password-reset).

Off unless ``SETTLETABLE_SMTP_PASSWORD`` is set. Always TLS with certificate checks.
Nothing here logs an address, a link or the server's reply.
"""
from contextlib import suppress
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
import logging
import os
import queue
import re
import smtplib
import ssl
import threading
from urllib.parse import urlparse

from settletable import identity

logger = logging.getLogger('settletable.mailer')

CONFIG_ERROR = 'invalid mail configuration'
DEFAULT_HOST = 'smtp.resend.com'
DEFAULT_PORT = 465
DEFAULT_USERNAME = 'resend'
IMPLICIT_TLS_PORTS = (465, 2465)
SMTP_TIMEOUT = 10
RETRY_WAIT = 5
QUEUE_SIZE = 50

_HOST_RE = re.compile(r'[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?')
_VISIBLE_RE = re.compile(r'[\x21-\x7e]{1,256}')


class MailError(Exception):
    """A message that was not accepted. ``temporary`` when trying again may help."""
    def __init__(self, reason, *, temporary):
        self.temporary = temporary
        super().__init__(reason)


@dataclass(frozen=True)
class MailConfig:
    host: str
    port: int
    username: str
    password: str = field(repr=False)
    sender: str

    @classmethod
    def from_env(cls, server_origin, environ=None):
        """``None`` unless ``SETTLETABLE_SMTP_PASSWORD`` is set; raises on a malformed setting."""
        env = os.environ if environ is None else environ

        def setting(name, default):
            return (env.get(name) or '').strip() or default

        password = setting('SETTLETABLE_SMTP_PASSWORD', None)
        if password is None:
            return None
        origin = urlparse(str(server_origin))
        host = setting('SETTLETABLE_SMTP_HOST', DEFAULT_HOST)
        port = setting('SETTLETABLE_SMTP_PORT', str(DEFAULT_PORT))
        username = setting('SETTLETABLE_SMTP_USERNAME', DEFAULT_USERNAME)
        sender = setting('SETTLETABLE_MAIL_FROM', f'no-reply@{origin.hostname}')
        try:
            sender = identity.normalize_email(sender)
        except identity.IdentityError:
            raise ValueError(CONFIG_ERROR) from None
        # The emailed link carries a secret, so it must not travel over plain HTTP.
        secure = origin.scheme == 'https' or origin.hostname in ('localhost', '127.0.0.1')
        if (not secure or _HOST_RE.fullmatch(host) is None or _VISIBLE_RE.fullmatch(password) is None
                or _VISIBLE_RE.fullmatch(username) is None
                or re.fullmatch(r'[0-9]{1,5}', port) is None or not 1 <= int(port) <= 65535):
            raise ValueError(CONFIG_ERROR)
        return cls(host, int(port), username, password, sender)


class SmtpMailer:
    def __init__(self, config):
        self.config = config

    def send(self, to, subject, text):
        config = self.config
        domain = config.sender.split('@', 1)[1]
        message = EmailMessage()
        message['From'] = f'SettleTable <{config.sender}>'
        message['To'] = to
        message['Subject'] = subject
        message['Date'] = formatdate(usegmt=True)
        message['Message-ID'] = make_msgid(domain=domain)
        message['Auto-Submitted'] = 'auto-generated'
        message.set_content(text)
        # Some Python versions decode an encoded word in an address, which would let a made-up
        # sign-up address put words and other recipients in this header (R9).
        if '=?' in to or [a.addr_spec for a in message['To'].addresses] != [to]:
            raise MailError('UnsafeRecipient', temporary=False)
        context = ssl.create_default_context()
        # local_hostname, so the greeting does not name this machine.
        options = {'timeout': SMTP_TIMEOUT, 'local_hostname': domain}
        try:
            if config.port in IMPLICIT_TLS_PORTS:
                client = smtplib.SMTP_SSL(config.host, config.port, context=context, **options)
            else:
                client = smtplib.SMTP(config.host, config.port, **options)
            try:
                if config.port not in IMPLICIT_TLS_PORTS:
                    client.starttls(context=context)  # raises when the server does not offer it
                client.login(config.username, config.password)
                client.send_message(message, config.sender, [to])
                # Accepted. A failed goodbye must not make the caller send it again.
                with suppress(smtplib.SMTPException, OSError):
                    client.quit()
            finally:
                client.close()
        except smtplib.SMTPResponseException as error:
            raise MailError(f'{type(error).__name__} {error.smtp_code}',
                            temporary=400 <= error.smtp_code < 500) from None
        except smtplib.SMTPRecipientsRefused as error:
            code = max(reply[0] for reply in error.recipients.values())
            raise MailError(f'SMTPRecipientsRefused {code}', temporary=400 <= code < 500) from None
        except (smtplib.SMTPException, OSError, ValueError) as error:
            # SMTPException is itself an OSError, so the ones that will not pass are named here.
            permanent = (not isinstance(error, OSError) or isinstance(error, ssl.SSLCertVerificationError)
                         or (isinstance(error, smtplib.SMTPException)
                             and not isinstance(error, smtplib.SMTPServerDisconnected)))
            raise MailError(type(error).__name__, temporary=not permanent) from None


class MailWorker:
    """Runs jobs one at a time on a background thread, so no request waits for (or reveals) them."""

    def __init__(self, *, size=QUEUE_SIZE, retry_wait=RETRY_WAIT):
        self._jobs = queue.Queue(maxsize=size)
        self._retry_wait = retry_wait
        self._thread = None
        self._lock = threading.Lock()
        self._stopping = threading.Event()

    def submit(self, job):
        """Queue ``job()``. False when the queue is full or closed."""
        with self._lock:
            if self._stopping.is_set():
                return False
            # Started on first use: after gunicorn has forked, and never on a site without email.
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name='settletable-mail', daemon=True)
                self._thread.start()
            try:
                self._jobs.put_nowait(job)
            except queue.Full:
                return False
            return True

    def send(self, mailer, to, subject, text):
        """Send from inside a job, trying once more after a temporary failure."""
        for last in (False, True):
            try:
                mailer.send(to, subject, text)
                return True
            except MailError as error:
                logger.warning('Account email not sent: %s', error)
                if last or not error.temporary:
                    return False
                self._stopping.wait(self._retry_wait)
        return False

    def retry_busy(self, call):
        """``call()``, tried again while the database is locked: nobody sees this failure."""
        for _ in range(4):
            try:
                return call()
            except ValueError as error:
                if getattr(error, 'code', None) != 'busy':
                    raise
                self._stopping.wait(self._retry_wait)
        return call()

    def _run(self):
        while True:
            job = self._jobs.get()
            try:
                if job is None:
                    return
                job()
            except Exception as error:
                logger.warning('Account email job failed: %s', type(error).__name__)
            finally:
                self._jobs.task_done()

    def wait_idle(self):
        """Block until every queued job has finished (tests)."""
        self._jobs.join()

    def close(self):
        """Stop for good, after the jobs already queued."""
        with self._lock:
            self._stopping.set()
            thread, self._thread = self._thread, None
        if thread is not None:
            try:
                self._jobs.put(None, timeout=1)
            except queue.Full:
                return  # a daemon thread; it ends with the process
            thread.join(timeout=SMTP_TIMEOUT)


def reset_link_email(origin, token, minutes):
    return ('Reset your SettleTable password', f'''Hello,

Someone asked to reset the password of the SettleTable account with this email address.

To choose a new password, open this link:

{origin}/#/reset-password?token={token}

The link works once and expires in {minutes} minutes.

If you did not ask for this, you can ignore this email. Your password has not changed.
Do not forward this email: anyone with the link can change your password.

SettleTable
{origin}
''')


def password_changed_email(origin):
    return ('Your SettleTable password was changed', f'''Hello,

The password of your SettleTable account was just changed using a link sent to this address.
Every device was signed out. Sign in again with the new password.

If this was not you, someone else may be able to read your email. Secure your email account
first, then reset the password again:

{origin}/#/forgot-password

To contact us, see {origin}/privacy

SettleTable
{origin}
''')
