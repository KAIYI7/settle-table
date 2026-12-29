"""Durable local draft acceptance. Not an Internet authentication endpoint."""
from dataclasses import dataclass, field
from fractions import Fraction
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import re
import secrets
import sqlite3
import time
import unicodedata

from . import calculation as calc
from . import identity
from .funding import (
    FundingSnapshot,
    ParticipantNetBalance,
    PayerContributionRecord,
    PendingContributionRecord,
    compute_net_balances,
    derive_contribution_id,
    derive_pending_contribution_id,
)
from .settlement import (
    ParticipantOutstandingBalance,
    PeerTransferRecord,
    PendingTransferRecord,
    SettlementSnapshot,
    SuggestedTransfer,
    compute_settlement,
    derive_transfer_id,
    derive_pending_transfer_id,
)

logger = logging.getLogger('settletable.authority')

# The only names store_receipt_photo writes; the sweep never deletes anything else.
_PHOTO_NAME = re.compile(r'([A-Za-z0-9][A-Za-z0-9_-]{0,63})_[0-9a-f]{16}\.(?:jpg|png|webp)')
_PHOTO_TMP_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}_[0-9a-f]{16}_[0-9a-f]{8}\.tmp')
# An upload holds its .tmp file for seconds, so one this old was left by a dead process.
_PHOTO_TMP_MAX_AGE_SECONDS = 3600
# In base64 this fits the 1 MiB JSON request limit.
PAYMENT_QR_MAX_BYTES = 524_288
TRANSFER_SCREENSHOT_MAX_BYTES = 524_288
# So many tiny reports cannot fill the disk: per sender, and per meal (about 15 MiB at most).
TRANSFER_SCREENSHOTS_PER_SENDER = 10
TRANSFER_SCREENSHOTS_PER_MEAL = 30


def _photo_file_prefix(meal_id):
    return re.sub(r'[^A-Za-z0-9_-]', '_', meal_id)


def _log_photo_cleanup_failure(error):
    # The type only: the message can hold a path, and filenames hold the meal id.
    logger.warning('Receipt photo cleanup failed: %s', type(error).__name__)


class AuthorityError(ValueError):
    """Safe public failure. Never includes credentials, commands or SQL."""
    def __init__(self, code):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class Participant:
    id: str
    name: str
    organizer: bool = False


@dataclass(frozen=True, slots=True)
class SessionGrant:
    participant_id: str
    credential: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class InvitationGrant:
    meal_id: str
    participant_id: str
    token: str = field(repr=False)
    expires: float | int


@dataclass(frozen=True, slots=True)
class InvitationInspection:
    valid: bool
    meal_id: str | None = None
    participant_name: str | None = None
    expires: float | int | None = None
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class InvitationRecord:
    participant_id: str
    created_at: float | int
    expires: float | int
    consumed: bool
    revoked: bool
    issue_id: str


@dataclass(frozen=True, slots=True)
class JoinRequestRecord:
    id: str
    participant_id: str
    display_name: str
    status: str
    created_at: float | int
    expires: float | int


@dataclass(frozen=True, slots=True)
class OrganizerClaimGrant:
    meal_id: str
    token: str = field(repr=False)
    expires: float | int
    issue_id: str


@dataclass(frozen=True, slots=True)
class OrganizerClaimInspection:
    valid: bool
    meal_id: str | None = None
    organizer_id: str | None = None
    organizer_name: str | None = None
    expires: float | int | None = None
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class BootstrapResult:
    meal_id: str
    sessions: tuple[SessionGrant, ...] = field(repr=False)
    organizer_claim: OrganizerClaimGrant | None = None


@dataclass(frozen=True, slots=True)
class AccountCredential:
    """An account session token presented in place of a meal credential.

    Its own type keeps it apart from bare meal credentials: a ``str`` is never
    treated as an account token, and an ``AccountCredential`` is never hashed
    in the meal-session domain.
    """
    token: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class AccountSessionGrant:
    account_id: str
    token: str = field(repr=False)
    expires: float | int
    created: bool = False


@dataclass(frozen=True, slots=True)
class PasswordResetGrant:
    email: str = field(repr=False)
    token: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class AccountInfo:
    account_id: str
    display_name: str
    email: str | None
    email_verified: bool
    providers: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class AccountSessionInfo:
    """One signed-in device (SPEC phase4 §5.2). Deliberately has no verifier or id (D1)."""
    current: bool
    device: str | None
    created_at: float
    last_active_at: float
    expires_at: float


@dataclass(frozen=True, slots=True)
class AccountMealMoney:
    """The account holder's own figures in a finalized meal (SPEC my-meals §3.2)."""
    share_sen: int
    paid_sen: int
    outstanding_sen: int


@dataclass(frozen=True, slots=True)
class AccountMeal:
    meal_id: str
    participant_id: str
    participant_name: str
    is_organizer: bool
    organizer_name: str | None
    people_count: int
    created_at: float | int | None
    saved_at: float | int
    status: str  # 'setup' | 'splitting' | 'settling' | 'settled' | 'unavailable'
    receipt_total_sen: int | None
    money: AccountMealMoney | None


@dataclass(frozen=True, slots=True)
class AccountMealList:
    meals: tuple[AccountMeal, ...]
    truncated: bool


MY_MEALS_LIMIT = 100


@dataclass(frozen=True, slots=True)
class RecentDiners:
    """Names from the account's past meals: suggested, and hidden by the person (SPEC recent-diners)."""
    names: tuple[str, ...]
    hidden: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _AccountVerifier:
    digest: bytes = field(repr=False)


@dataclass(frozen=True, slots=True)
class ReceiptItem:
    id: str
    label: str
    quantity: int | Fraction = 1
    line_sen: int | None = None


@dataclass(frozen=True, slots=True)
class ReceiptAdjustment:
    id: str
    label: str
    kind: str
    amount_sen: int | None
    eligible_item_ids: tuple[str, ...]
    rationale: str
    scope_mode: str | None = None


@dataclass(frozen=True, slots=True)
class Receipt:
    items: tuple[ReceiptItem, ...] = ()
    subtotal_sen: int | None = None
    total_sen: int | None = None
    adjustments: tuple[ReceiptAdjustment, ...] = ()
    included_tax_sen: int | None = 0


@dataclass(frozen=True, slots=True)
class ReplaceReceipt:
    command_id: str
    expected_revision: int
    expected_financial_revision: int
    receipt: Receipt


@dataclass(frozen=True, slots=True)
class SetOwnQuantity:
    command_id: str
    item_id: str
    quantity: int | Fraction | None
    expected_item_revision: int
    expected_financial_revision: int


@dataclass(frozen=True, slots=True)
class AssignParticipantQuantity:
    command_id: str
    participant_id: str
    item_id: str
    quantity: int | Fraction | None
    expected_item_revision: int
    expected_financial_revision: int


@dataclass(frozen=True, slots=True)
class AllocationSpec:
    participant_id: str
    quantity: int | Fraction


@dataclass(frozen=True, slots=True)
class SetItemAllocations:
    command_id: str
    item_id: str
    allocations: tuple[AllocationSpec, ...]
    expected_item_revision: int
    expected_financial_revision: int


@dataclass(frozen=True, slots=True)
class ReviewReceipt:
    command_id: str
    expected_revision: int
    expected_financial_revision: int
    receipt_digest: str


@dataclass(frozen=True, slots=True)
class Finalize:
    command_id: str
    expected_revision: int
    expected_financial_revision: int


@dataclass(frozen=True, slots=True)
class RevokeSession:
    command_id: str
    expected_revision: int
    participant_id: str


@dataclass(frozen=True, slots=True)
class RevokeMembership:
    command_id: str
    expected_revision: int
    participant_id: str


@dataclass(frozen=True, slots=True)
class RevokeInvitation:
    command_id: str
    expected_revision: int
    participant_id: str


@dataclass(frozen=True, slots=True)
class RecordContribution:
    command_id: str
    expected_revision: int
    participant_id: str
    amount_sen: int
    payment_method: str | None = None
    separate_payment: bool = False


@dataclass(frozen=True, slots=True)
class ReverseContribution:
    command_id: str
    expected_revision: int
    contribution_id: str
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class RecordTransfer:
    command_id: str
    expected_revision: int
    sender_id: str
    receiver_id: str
    amount_sen: int
    note: str | None = None
    separate_payment: bool = False


@dataclass(frozen=True, slots=True)
class ReverseTransfer:
    command_id: str
    expected_revision: int
    transfer_id: str
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class ReportContribution:
    command_id: str
    expected_revision: int
    participant_id: str
    amount_sen: int
    payment_method: str | None = None


@dataclass(frozen=True, slots=True)
class ConfirmContribution:
    command_id: str
    expected_revision: int
    report_id: str
    separate_payment: bool = False


@dataclass(frozen=True, slots=True)
class DeclineContribution:
    command_id: str
    expected_revision: int
    report_id: str
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class CancelContribution:
    command_id: str
    expected_revision: int
    report_id: str


@dataclass(frozen=True, slots=True)
class ReportTransfer:
    command_id: str
    expected_revision: int
    sender_id: str
    receiver_id: str
    amount_sen: int
    note: str | None = None


@dataclass(frozen=True, slots=True)
class ConfirmTransfer:
    command_id: str
    expected_revision: int
    report_id: str
    separate_payment: bool = False


@dataclass(frozen=True, slots=True)
class DeclineTransfer:
    command_id: str
    expected_revision: int
    report_id: str
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class CancelTransfer:
    command_id: str
    expected_revision: int
    report_id: str


@dataclass(frozen=True, slots=True)
class Claim:
    item_id: str
    participant_id: str
    quantity: Fraction
    financial_revision: int
    status: str
    assigned_by: str | None = None


@dataclass(frozen=True, slots=True)
class ItemState:
    item_id: str
    item_revision: int


@dataclass(frozen=True, slots=True)
class ReviewRecord:
    participant_id: str
    financial_revision: int
    receipt_digest: str
    command_id: str


@dataclass(frozen=True, slots=True)
class AcceptedResult:
    command_id: str
    kind: str
    revision: int
    financial_revision: int
    changed_claims: tuple[Claim, ...]
    calculation: calc.Calculation | None
    canonical_bytes: bytes = field(repr=False)
    contribution_id: str | None = None
    transfer_id: str | None = None
    report_id: str | None = None


@dataclass(frozen=True, slots=True)
class PaymentDetailsRecord:
    """How to pay one person (SPEC payment-details). The image itself is read separately."""
    participant_id: str
    label: str | None
    account: str | None
    has_qr: bool
    qr_version: str | None
    updated_at: float


@dataclass(frozen=True, slots=True)
class TransferScreenshotRecord:
    """An image on a pending report (SPEC transfer-screenshot). The image is read separately."""
    report_id: str
    version: str
    updated_at: float


@dataclass(frozen=True, slots=True)
class DraftSnapshot:
    meal_id: str
    revision: int
    financial_revision: int
    receipt_digest: str | None
    receipt: Receipt | None
    items: tuple[ItemState, ...]
    claims: tuple[Claim, ...]
    review: ReviewRecord | None
    calculation: calc.Calculation | None
    finalized: bool
    issues: tuple[str, ...]
    participants: tuple[Participant, ...]
    inactive_participant_ids: tuple[str, ...]
    invitations: tuple[InvitationRecord, ...] = ()
    join_requests: tuple[JoinRequestRecord, ...] = ()
    has_receipt_photo: bool = False
    receipt_photo: dict | None = None
    finalized_revision: int | None = None
    funding: FundingSnapshot | None = None
    contributions: tuple[PayerContributionRecord, ...] = ()
    transfers: tuple[PeerTransferRecord, ...] = ()
    settlement: SettlementSnapshot | None = None
    receipt_photo_shared: bool = False
    notion_export_status: str | None = None
    notion_public_url: str | None = None
    pending_contributions: tuple[PendingContributionRecord, ...] = ()
    pending_transfers: tuple[PendingTransferRecord, ...] = ()
    payment_details: tuple[PaymentDetailsRecord, ...] = ()
    transfer_screenshots: tuple[TransferScreenshotRecord, ...] = ()


def _require(condition, code='invalid_input'):
    if not condition:
        raise AuthorityError(code)


def _id(value):
    _require(type(value) is str and 1 <= len(value) <= 64
             and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]*', value) is not None)


def _text(value, maximum):
    _require(type(value) is str and 1 <= len(value) <= maximum)
    _require(not any(unicodedata.category(c) in ('Cc', 'Cs') for c in value))
    _require(any(not c.isspace() and unicodedata.category(c) != 'Cf' for c in value))


def _image(value, max_bytes):
    _require(type(value) is tuple and len(value) == 2, 'invalid_image')
    _require(type(value[0]) is bytes and 1 <= len(value[0]) <= max_bytes, 'invalid_image')
    _require(value[1] in ('image/png', 'image/jpeg', 'image/webp'), 'invalid_image')


def _plain_line(value, maximum):
    # Shown to someone about to send money, so what they see must be what they copy: no
    # zero-width or direction-changing characters, and nothing that breaks the line.
    _text(value, maximum)
    _require(not any(unicodedata.category(c) in ('Cf', 'Zl', 'Zp') for c in value))


def _pay_account(value):
    # Copied into a banking app, so only characters that look like what they are.
    _plain_line(value, 60)
    _require(value.isascii() and any(c.isalnum() for c in value))


def _tuple(value, maximum, minimum=0):
    _require(type(value) is tuple and minimum <= len(value) <= maximum)


def _wire(value):
    data = json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(',', ':'),
                      allow_nan=False).encode('ascii')
    _require(len(data) <= 1_048_576, 'resource_limit')
    return data


def _account_verifier(credential):
    _require(type(credential) is AccountCredential, 'invalid_session')
    try:
        return _AccountVerifier(identity.account_session_verifier(credential.token))
    except identity.IdentityError:
        raise AuthorityError('invalid_session') from None


def _verifier(credential):
    """Meal-scoped verifier. Account credentials yield an opaque ``_AccountVerifier``
    that only ``_authenticate`` understands; anywhere else it fails closed because
    sqlite3 cannot bind it."""
    if type(credential) is AccountCredential:
        return _account_verifier(credential)
    _require(type(credential) is str and len(credential) == 43
             and re.fullmatch(r'[A-Za-z0-9_-]{43}', credential) is not None,
             'invalid_session')
    return hashlib.sha256(b'settletable-local-session-v1\0' + credential.encode('ascii')).digest()


def _invitation_verifier(token):
    _require(type(token) is str and len(token) == 43
             and re.fullmatch(r'[A-Za-z0-9_-]{43}', token) is not None,
             'invalid_invitation')
    return hashlib.sha256(b'settletable-invitation-v1\0' + token.encode('ascii')).digest()


def _join_claim_verifier(token):
    _require(type(token) is str and len(token) == 43
             and re.fullmatch(r'[A-Za-z0-9_-]{43}', token) is not None,
             'invalid_token')
    return hashlib.sha256(b'settletable-join-claim-v1\0' + token.encode('ascii')).digest()


def _organizer_claim_verifier(token):
    _require(type(token) is str and len(token) == 43
             and re.fullmatch(r'[A-Za-z0-9_-]{43}', token) is not None,
             'invalid_organizer_claim')
    return hashlib.sha256(b'settletable-organizer-claim-v1\0' + token.encode('ascii')).digest()


def _revision(value):
    _require(type(value) is int and 0 <= value < 9_223_372_036_854_775_807)


def _money(value, *, signed=False):
    if value is not None:
        _require(type(value) is int and abs(value) <= 1_000_000_000
                 and (signed or value >= 0))


def _rational(value):
    _require(type(value) in (int, Fraction))
    _require(0 < value.numerator <= 1_000_000_000 and value.denominator <= 1_000_000)
    _require(value <= 1_000_000)
    return [value.numerator, value.denominator]


def _receipt_data(receipt):
    _require(type(receipt) is Receipt)
    _tuple(receipt.items, 500)
    _tuple(receipt.adjustments, 100)
    for amount in (receipt.subtotal_sen, receipt.total_sen, receipt.included_tax_sen):
        _money(amount)
    ids, items = set(), []
    for item in receipt.items:
        _require(type(item) is ReceiptItem)
        _id(item.id)
        _require(item.id not in ids)
        ids.add(item.id)
        _text(item.label, 160)
        quantity = _rational(item.quantity)
        _money(item.line_sen)
        items.append({'id': item.id, 'label': item.label, 'quantity': quantity, 'line_sen': item.line_sen})
    _require(sum(i.line_sen or 0 for i in receipt.items) <= 1_000_000_000)
    changes = []
    for change in receipt.adjustments:
        _require(type(change) is ReceiptAdjustment)
        _id(change.id)
        _require(change.id not in ids)
        ids.add(change.id)
        _text(change.label, 160)
        _text(change.rationale, 500)
        _require(type(change.kind) is str and change.kind in ('tax', 'service', 'discount', 'rounding'))
        _money(change.amount_sen, signed=True)
        if change.amount_sen is not None:
            _require(not (change.kind in ('tax', 'service') and change.amount_sen < 0)
                     and not (change.kind == 'discount' and change.amount_sen > 0))
        _require(change.scope_mode in (None, 'all_items', 'fixed_items'))
        _tuple(change.eligible_item_ids, 500, 1)
        scope = set()
        for item_id in change.eligible_item_ids:
            _id(item_id)
            _require(item_id in {i.id for i in receipt.items} and item_id not in scope)
            scope.add(item_id)
        if change.scope_mode == 'all_items':
            _require(scope == {i.id for i in receipt.items})
        entry = {'id': change.id, 'label': change.label, 'kind': change.kind,
                 'amount_sen': change.amount_sen, 'eligible_item_ids': sorted(scope),
                 'rationale': change.rationale}
        if change.scope_mode is not None:
            entry['scope_mode'] = change.scope_mode
        changes.append(entry)
    return {'items': sorted(items, key=lambda i: i['id']), 'subtotal_sen': receipt.subtotal_sen,
            'total_sen': receipt.total_sen, 'adjustments': sorted(changes, key=lambda a: a['id']),
            'included_tax_sen': receipt.included_tax_sen}


def _decode_receipt(data):
    if data is None:
        return None
    return Receipt(tuple(ReceiptItem(i['id'], i['label'], Fraction(*i['quantity']), i['line_sen'])
                         for i in data['items']), data['subtotal_sen'], data['total_sen'],
                   tuple(ReceiptAdjustment(a['id'], a['label'], a['kind'], a['amount_sen'],
                                           tuple(a['eligible_item_ids']), a['rationale'], a.get('scope_mode'))
                         for a in data['adjustments']), data['included_tax_sen'])


def _receipt_digest(receipt):
    return None if receipt is None else hashlib.sha256(b'settletable-receipt-v1\0' + _wire(receipt)).hexdigest()


def _command_data(command):
    _require(type(command) in (ReplaceReceipt, SetOwnQuantity, AssignParticipantQuantity, SetItemAllocations, ReviewReceipt, Finalize,
                               RevokeSession, RevokeMembership, RevokeInvitation,
                               RecordContribution, ReverseContribution,
                               RecordTransfer, ReverseTransfer,
                               ReportContribution, ConfirmContribution, DeclineContribution, CancelContribution,
                               ReportTransfer, ConfirmTransfer, DeclineTransfer, CancelTransfer))
    _id(command.command_id)
    data = {'contract': 'settletable-command-v1', 'kind': type(command).__name__, 'command_id': command.command_id}
    if type(command) is SetOwnQuantity:
        _id(command.item_id)
        _revision(command.expected_item_revision)
        data.update(item_id=command.item_id, quantity=None if command.quantity is None else _rational(command.quantity),
                    expected_item_revision=command.expected_item_revision)
    elif type(command) is AssignParticipantQuantity:
        _id(command.participant_id)
        _id(command.item_id)
        _revision(command.expected_item_revision)
        data.update(participant_id=command.participant_id, item_id=command.item_id,
                    quantity=None if command.quantity is None else _rational(command.quantity),
                    expected_item_revision=command.expected_item_revision)
    elif type(command) is SetItemAllocations:
        _id(command.item_id)
        _revision(command.expected_item_revision)
        _require(isinstance(command.allocations, (tuple, list)))
        _require(len(command.allocations) <= 500)
        alloc_data = []
        for a in command.allocations:
            if isinstance(a, AllocationSpec):
                pid = a.participant_id
                qty = a.quantity
            elif isinstance(a, (tuple, list)) and len(a) == 2:
                pid, qty = a
            elif isinstance(a, dict) and 'participant_id' in a and 'quantity' in a:
                pid, qty = a['participant_id'], a['quantity']
            else:
                _require(False, 'invalid_input')
            _id(pid)
            alloc_data.append({'participant_id': pid, 'quantity': _rational(qty)})
        data.update(item_id=command.item_id,
                    allocations=alloc_data,
                    expected_item_revision=command.expected_item_revision)
    elif type(command) is RecordContribution:
        _revision(command.expected_revision)
        data['expected_revision'] = command.expected_revision
        _id(command.participant_id)
        _money(command.amount_sen)
        _require(1 <= command.amount_sen <= 1_000_000_000, 'invalid_input')
        method = command.payment_method
        if method is not None:
            _require(method in ('cash', 'card', 'ewallet', 'bank_transfer', 'other'), 'invalid_input')
        data.update(participant_id=command.participant_id, amount_sen=command.amount_sen,
                    payment_method=method)
    elif type(command) is ReverseContribution:
        _revision(command.expected_revision)
        data['expected_revision'] = command.expected_revision
        _id(command.contribution_id)
        reason = command.reason
        if reason is not None:
            _text(reason, 200)
        data.update(contribution_id=command.contribution_id, reason=reason)
    elif type(command) is RecordTransfer:
        _revision(command.expected_revision)
        data['expected_revision'] = command.expected_revision
        _id(command.sender_id)
        _id(command.receiver_id)
        _require(command.sender_id != command.receiver_id, 'self_transfer_prohibited')
        _money(command.amount_sen)
        _require(1 <= command.amount_sen <= 1_000_000_000, 'invalid_input')
        note = command.note
        if note is not None:
            _text(note, 200)
        data.update(sender_id=command.sender_id, receiver_id=command.receiver_id,
                    amount_sen=command.amount_sen, note=note)
    elif type(command) is ReverseTransfer:
        _revision(command.expected_revision)
        data['expected_revision'] = command.expected_revision
        _id(command.transfer_id)
        reason = command.reason
        if reason is not None:
            _text(reason, 200)
        data.update(transfer_id=command.transfer_id, reason=reason)
    elif type(command) is ReportContribution:
        _revision(command.expected_revision)
        data['expected_revision'] = command.expected_revision
        _id(command.participant_id)
        _money(command.amount_sen)
        _require(1 <= command.amount_sen <= 1_000_000_000, 'invalid_input')
        method = command.payment_method
        if method is not None:
            _require(method in ('cash', 'card', 'ewallet', 'bank_transfer', 'other'), 'invalid_input')
        data.update(participant_id=command.participant_id, amount_sen=command.amount_sen,
                    payment_method=method)
    elif type(command) is ConfirmContribution:
        _revision(command.expected_revision)
        data['expected_revision'] = command.expected_revision
        _id(command.report_id)
        data.update(report_id=command.report_id)
    elif type(command) is DeclineContribution:
        _revision(command.expected_revision)
        data['expected_revision'] = command.expected_revision
        _id(command.report_id)
        reason = command.reason
        if reason is not None:
            _text(reason, 200)
        data.update(report_id=command.report_id, reason=reason)
    elif type(command) is CancelContribution:
        _revision(command.expected_revision)
        data['expected_revision'] = command.expected_revision
        _id(command.report_id)
        data.update(report_id=command.report_id)
    elif type(command) is ReportTransfer:
        _revision(command.expected_revision)
        data['expected_revision'] = command.expected_revision
        _id(command.sender_id)
        _id(command.receiver_id)
        _require(command.sender_id != command.receiver_id, 'self_transfer_prohibited')
        _money(command.amount_sen)
        _require(1 <= command.amount_sen <= 1_000_000_000, 'invalid_input')
        note = command.note
        if note is not None:
            _text(note, 200)
        data.update(sender_id=command.sender_id, receiver_id=command.receiver_id,
                    amount_sen=command.amount_sen, note=note)
    elif type(command) is ConfirmTransfer:
        _revision(command.expected_revision)
        data['expected_revision'] = command.expected_revision
        _id(command.report_id)
        data.update(report_id=command.report_id)
    elif type(command) is DeclineTransfer:
        _revision(command.expected_revision)
        data['expected_revision'] = command.expected_revision
        _id(command.report_id)
        reason = command.reason
        if reason is not None:
            _text(reason, 200)
        data.update(report_id=command.report_id, reason=reason)
    elif type(command) is CancelTransfer:
        _revision(command.expected_revision)
        data['expected_revision'] = command.expected_revision
        _id(command.report_id)
        data.update(report_id=command.report_id)
    else:
        _revision(command.expected_revision)
        data['expected_revision'] = command.expected_revision
    if type(command) in (ReplaceReceipt, SetOwnQuantity, AssignParticipantQuantity, SetItemAllocations, ReviewReceipt, Finalize):
        _revision(command.expected_financial_revision)
        data['expected_financial_revision'] = command.expected_financial_revision
    if type(command) is ReplaceReceipt:
        data['receipt'] = _receipt_data(command.receipt)
    if type(command) is ReviewReceipt:
        _require(type(command.receipt_digest) is str and re.fullmatch(r'[0-9a-f]{64}', command.receipt_digest))
        data['receipt_digest'] = command.receipt_digest
    if type(command) in (RevokeSession, RevokeMembership, RevokeInvitation):
        _id(command.participant_id)
        data['participant_id'] = command.participant_id
    if type(command) in (RecordContribution, ConfirmContribution, RecordTransfer, ConfirmTransfer):
        _require(type(command.separate_payment) is bool)
        if command.separate_payment:  # left out when false, so requests saved by older versions still match
            data['separate_payment'] = True
    return data


def _claims(state):
    return tuple(Claim(c['item_id'], c['participant_id'], Fraction(*c['quantity']),
                       c['financial_revision'], 'confirmed' if c['financial_revision'] == state['financial_revision'] else 'pending',
                       c.get('assigned_by'))
                 for c in sorted(state['claims'], key=lambda c: (c['item_id'], c['participant_id'])))


def _decode_result(wire):
    data = json.loads(wire)
    claims = tuple(Claim(c['item_id'], c['participant_id'], Fraction(*c['quantity']),
                         c['financial_revision'], c['status'], c.get('assigned_by')) for c in data['changed_claims'])
    return AcceptedResult(data['command_id'], data['kind'], data['revision'],
                          data['financial_revision'], claims, _decode_calculation(data['calculation']), wire,
                          data.get('contribution_id'),
                          data.get('transfer_id'),
                          data.get('report_id'))


def _calculation_data(result):
    def amounts(rows):
        return [{'participant_id': p.participant_id, 'sen': p.sen} for p in rows]
    def sources(rows):
        return [{'source_id': source.source_id, 'shares': amounts(source.shares)} for source in rows]
    return {'items': sources(result.items), 'adjustments': sources(result.adjustments),
            'consumption': amounts(result.consumption)}


def _decode_calculation(data):
    if data is None:
        return None
    def amounts(rows):
        return tuple(calc.PersonAmount(p['participant_id'], p['sen']) for p in rows)
    def sources(rows):
        return tuple(calc.SourceAllocation(s['source_id'], amounts(s['shares'])) for s in rows)
    return calc.Calculation(sources(data['items']), sources(data['adjustments']), amounts(data['consumption']))


def _claim_data(claim):
    data = {'item_id': claim.item_id, 'participant_id': claim.participant_id,
            'quantity': [claim.quantity.numerator, claim.quantity.denominator],
            'financial_revision': claim.financial_revision, 'status': claim.status}
    if claim.assigned_by is not None:
        data['assigned_by'] = claim.assigned_by
    return data


# Additive account identity schema (.scratch/account-identity/SPEC.md §5).
# Providers and association methods are validated in code, not with CHECK, so
# later providers need no table rebuild. The organizer role is never stored
# here; it is always read from participants.organizer.
_ACCOUNT_SCHEMA = '''
    CREATE TABLE IF NOT EXISTS accounts (
        id TEXT PRIMARY KEY, email TEXT COLLATE NOCASE, email_verified_at REAL,
        display_name TEXT NOT NULL, created_at REAL NOT NULL,
        status TEXT NOT NULL DEFAULT 'active');
    CREATE UNIQUE INDEX IF NOT EXISTS idx_accounts_verified_email ON accounts(email)
        WHERE email IS NOT NULL AND email_verified_at IS NOT NULL;
    CREATE TABLE IF NOT EXISTS account_identities (
        id TEXT PRIMARY KEY, account_id TEXT NOT NULL REFERENCES accounts(id),
        provider TEXT NOT NULL, provider_subject TEXT NOT NULL, provider_email TEXT COLLATE NOCASE,
        created_at REAL NOT NULL, last_used_at REAL NOT NULL,
        UNIQUE(provider, provider_subject));
    CREATE INDEX IF NOT EXISTS idx_account_identities_account ON account_identities(account_id);
    CREATE TABLE IF NOT EXISTS account_passwords (
        account_id TEXT PRIMARY KEY REFERENCES accounts(id), scheme TEXT NOT NULL,
        n INTEGER NOT NULL, r INTEGER NOT NULL, p INTEGER NOT NULL,
        salt BLOB NOT NULL, hash BLOB NOT NULL, updated_at REAL NOT NULL,
        version INTEGER NOT NULL DEFAULT 1);
    CREATE TABLE IF NOT EXISTS account_sessions (
        verifier BLOB PRIMARY KEY, account_id TEXT NOT NULL REFERENCES accounts(id),
        created_at REAL NOT NULL, expires_at REAL NOT NULL,
        revoked INTEGER NOT NULL DEFAULT 0, last_active_at REAL NOT NULL);
    CREATE INDEX IF NOT EXISTS idx_account_sessions_account
        ON account_sessions(account_id, revoked, expires_at);
    CREATE TABLE IF NOT EXISTS account_meal_memberships (
        account_id TEXT NOT NULL REFERENCES accounts(id),
        meal_id TEXT NOT NULL REFERENCES meals(id), participant_id TEXT NOT NULL,
        associated_at REAL NOT NULL, association_method TEXT NOT NULL,
        revoked INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(account_id, meal_id), UNIQUE(meal_id, participant_id),
        FOREIGN KEY(meal_id, participant_id) REFERENCES participants(meal_id, id));
    CREATE TABLE IF NOT EXISTS account_login_throttle (
        key BLOB PRIMARY KEY, failures INTEGER NOT NULL,
        window_start REAL NOT NULL, locked_until REAL NOT NULL);
    CREATE TABLE IF NOT EXISTS account_password_resets (
        verifier BLOB PRIMARY KEY, account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
        password_version INTEGER NOT NULL, created_at REAL NOT NULL, expires_at REAL NOT NULL);
    CREATE INDEX IF NOT EXISTS idx_account_password_resets_account
        ON account_password_resets(account_id, created_at);
    CREATE TABLE IF NOT EXISTS account_audit_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT, created_at REAL NOT NULL, event TEXT NOT NULL,
        account_id TEXT, meal_id TEXT, participant_id TEXT, detail TEXT);
    CREATE INDEX IF NOT EXISTS idx_account_audit_account ON account_audit_events(account_id, id);
    CREATE TABLE IF NOT EXISTS account_hidden_diners (
        account_id TEXT NOT NULL REFERENCES accounts(id), name_digest BLOB NOT NULL,
        hidden_at REAL NOT NULL, PRIMARY KEY(account_id, name_digest));
'''

# Account security audit log (.scratch/account-phase4/SPEC.md §3). Event and detail
# values come only from this table, so request text can never reach a row (A2).
_AUDIT_EVENTS = {
    'account_created': frozenset({'password', 'google'}),
    'signin_succeeded': frozenset({'password', 'google'}),
    'signin_failed': frozenset({'password', 'google_cancelled', 'google_exchange_failed',
                                'google_token_invalid', 'signin_failed'}),
    'password_changed': frozenset({None}),
    'password_reset_requested': frozenset({None}),
    'password_reset': frozenset({None}),
    'signed_out': frozenset({None}),
    'signed_out_everywhere': frozenset({None}),
    'signed_out_other_devices': frozenset({None}),
    'seat_linked': frozenset({'creator', 'verified_link'}),
    'seat_unlinked': frozenset({'seat_revoked', 'seat_rekeyed'}),
    'admin_linked_organizer': frozenset({'cli'}),
    'admin_deleted_account': frozenset({'cli'}),
    'admin_deleted_meal': frozenset({'cli'}),
    'admin_deleted_photo': frozenset({'cli'}),
    'admin_removed_diner': frozenset({'cli'}),
}
# A3: newest rows kept per account (failures pooled separately so a password-guessing
# burst cannot evict the account's other history), for rows with no account, and overall.
AUDIT_KEEP_FAILURES_PER_ACCOUNT = 50
AUDIT_KEEP_OTHER_PER_ACCOUNT = 200
AUDIT_KEEP_ANONYMOUS = 1000
AUDIT_KEEP_TOTAL = 200000
# The total backstop counts rows (ids grow faster than the table, since pool pruning
# deletes rows), and that count scans the primary key, so it runs every N inserts.
AUDIT_TOTAL_CHECK_EVERY = 1000

ACCOUNT_SESSION_TTL = 2592000
_ACCOUNT_SESSION_TTL_RANGE = (300, 7776000)
_ACCOUNT_SESSION_CAP = 20
_ACCOUNT_ACTIVITY_INTERVAL = 300
_LOGIN_WINDOW = 900
_LOGIN_MAX_FAILURES = 10
_LOGIN_LOCK = 900
# SPEC password-reset R3, R7. The daily total keeps links plus notices under 100 emails.
PASSWORD_RESET_TTL = 1800
_RESETS_PER_HOUR = 3
_RESETS_PER_DAY = 5
_RESETS_TOTAL_PER_DAY = 40
_IDENTITY_PROVIDERS = ('password', 'google')
_EXTERNAL_PROVIDERS = ('google',)


def _session_ttl_ok(value):
    low, high = _ACCOUNT_SESSION_TTL_RANGE
    _require(type(value) is int and low <= value <= high)


@dataclass(frozen=True, slots=True)
class OrganizerLinkPlan:
    """What ``link-organizer`` would do (SPEC phase4 §4.2). Never holds secrets."""
    action: str            # 'link' or 'already_linked'
    meal_id: str
    participant_id: str
    participant_name: str
    account_id: str
    account_name: str


def plan_organizer_link(db, meal_id, account_id):
    """Decide the organizer link on an open connection, inside the caller's transaction.

    Shared by the read-only dry run and the write, so both apply the same rules.
    Refusals raise ``AuthorityError`` with a stable code and change nothing."""
    _id(meal_id)
    _id(account_id)
    tables = {row[0] for row in db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('accounts','account_meal_memberships')")}
    _require(tables == {'accounts', 'account_meal_memberships'}, 'accounts_not_initialized')
    _require(db.execute('SELECT 1 FROM meals WHERE id=?', (meal_id,)).fetchone() is not None, 'meal_not_found')
    organizers = db.execute('''SELECT id, name FROM participants
        WHERE meal_id=? AND organizer=1 AND active=1''', (meal_id,)).fetchall()
    _require(len(organizers) == 1, 'no_active_organizer')
    participant_id, participant_name = organizers[0]
    account = db.execute('SELECT display_name, status FROM accounts WHERE id=?', (account_id,)).fetchone()
    _require(account is not None, 'account_not_found')
    _require(account[1] == 'active', 'account_inactive')
    seat = db.execute('''SELECT account_id FROM account_meal_memberships
        WHERE meal_id=? AND participant_id=? AND revoked=0''', (meal_id, participant_id)).fetchone()
    held = db.execute('''SELECT participant_id FROM account_meal_memberships
        WHERE account_id=? AND meal_id=? AND revoked=0''', (account_id, meal_id)).fetchone()
    if seat is not None and seat[0] == account_id:
        action = 'already_linked'
    else:
        _require(seat is None, 'seat_held_by_other_account')
        _require(held is None, 'account_holds_other_seat')
        action = 'link'
    return OrganizerLinkPlan(action, meal_id, participant_id, participant_name, account_id, account[0])


def _device_label_ok(value):
    _require(value is None or value in identity.DEVICE_LABELS)


def _identity_call(function, *args):
    try:
        return function(*args)
    except identity.IdentityError as error:
        raise AuthorityError(error.code) from None


# --- Recent diners (.scratch/recent-diners/SPEC.md) ---
RECENT_DINERS_LIMIT = 12
RECENT_DINERS_MEALS = 100
HIDDEN_DINERS_LIMIT = 200
_HIDDEN_DINER_DOMAIN = b'settletable-hidden-diner-v1\0'
_FORM_NAME_MAX = 40  # public_creation.validate_inputs refuses a longer name


def removed_diner_name(participant_id):
    """What erasure.remove_diner_rows writes in place of a person's name."""
    return f'Removed diner ({participant_id})'


def diner_key(name):
    """Equal for names that differ only in case, Unicode form or spacing (R4)."""
    _text(name, 80)
    folded = unicodedata.normalize('NFKC', name).casefold()
    return ' '.join(unicodedata.normalize('NFKC', folded).split())


def hidden_diner_digest(account_id, key):
    return hashlib.sha256(_HIDDEN_DINER_DOMAIN + account_id.encode() + b'\0' + key.encode()).digest()


def past_diners(db, account_id, *, meals=RECENT_DINERS_MEALS):
    """{key: name} for the people in the account's newest ``meals`` (-1 for all), most shared
    meals first, then most recent. Live seats only, never the account's own (R1-R5)."""
    rows = db.execute('''WITH own AS (
            SELECT m.meal_id, m.participant_id, COALESCE(
                (SELECT MIN(c.created_at) FROM organizer_claims c WHERE c.meal_id=m.meal_id), m.associated_at) AS made
            FROM account_meal_memberships m
            JOIN participants me ON me.meal_id=m.meal_id AND me.id=m.participant_id AND me.active=1
            WHERE m.account_id=? AND m.revoked=0
            ORDER BY made DESC, m.meal_id LIMIT ?)
        SELECT p.meal_id, p.id, p.name FROM own
        JOIN participants p ON p.meal_id=own.meal_id AND p.id!=own.participant_id AND p.active=1
        ORDER BY own.made DESC, own.meal_id, p.id''', (account_id, meals)).fetchall()
    names, shared = {}, {}
    for meal_id, participant_id, name in rows:
        shown = ' '.join(unicodedata.normalize('NFC', name).split())
        if name == removed_diner_name(participant_id) or not 1 <= len(shown) <= _FORM_NAME_MAX \
                or any(unicodedata.category(c).startswith('C') for c in shown):
            continue  # erased, or a name the create form would refuse (R2, R3)
        key = diner_key(shown)
        names.setdefault(key, shown)  # rows come newest first
        shared.setdefault(key, set()).add(meal_id)
    return {key: names[key] for key in sorted(names, key=lambda key: -len(shared[key]))}


class Authority:
    """One SQLite connection; each instance may be used by its owning thread."""
    def __init__(self, path, *, clock=time.time, failure_hook=None, storage_dir=None,
                 password_hasher=None):
        self._clock = clock if clock is not None else time.time
        self._failure_hook = failure_hook
        self._password_hasher = password_hasher if password_hasher is not None else identity.ScryptHasher()
        self._db = None
        self._temp_storage_dir = None
        if storage_dir is not None:
            self.storage_dir = Path(storage_dir)
        elif str(path) == ':memory:':
            import tempfile
            self._temp_storage_dir = tempfile.TemporaryDirectory()
            self.storage_dir = Path(self._temp_storage_dir.name)
        else:
            self.storage_dir = Path(path).parent / 'receipt_photos'
        try:
            self.storage_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        try:
            options = {'isolation_level': None, 'timeout': 1.0}
            if hasattr(sqlite3, 'LEGACY_TRANSACTION_CONTROL'):
                options['autocommit'] = sqlite3.LEGACY_TRANSACTION_CONTROL
            self._db = sqlite3.connect(path, **options)
            self._db.execute('PRAGMA foreign_keys=ON')
            self._db.execute('PRAGMA journal_mode=WAL')
            self._db.execute('PRAGMA busy_timeout=1000')
            # Overwrite the freed pages of deleted personal data, also when a trigger deletes it.
            # A copy can stay in the WAL until a later checkpoint reuses it.
            self._db.execute('PRAGMA secure_delete=ON')
            self._db.executescript('''
                CREATE TABLE IF NOT EXISTS meals (
                    id TEXT PRIMARY KEY, state BLOB NOT NULL);
                CREATE TABLE IF NOT EXISTS participants (
                    meal_id TEXT NOT NULL REFERENCES meals(id), id TEXT NOT NULL,
                    name TEXT NOT NULL, organizer INTEGER NOT NULL, active INTEGER NOT NULL,
                    PRIMARY KEY(meal_id,id));
                CREATE TABLE IF NOT EXISTS sessions (
                    verifier BLOB PRIMARY KEY, meal_id TEXT NOT NULL, participant_id TEXT NOT NULL,
                    expires REAL NOT NULL, revoked INTEGER NOT NULL,
                    UNIQUE(meal_id,participant_id),
                    FOREIGN KEY(meal_id,participant_id) REFERENCES participants(meal_id,id));
                CREATE TABLE IF NOT EXISTS commands (
                    meal_id TEXT NOT NULL, participant_id TEXT NOT NULL, command_id TEXT NOT NULL,
                    body BLOB NOT NULL, digest BLOB NOT NULL, result BLOB NOT NULL,
                    security INTEGER NOT NULL,
                    PRIMARY KEY(meal_id,participant_id,command_id),
                    FOREIGN KEY(meal_id,participant_id) REFERENCES participants(meal_id,id));
                CREATE TABLE IF NOT EXISTS invitations (
                    verifier BLOB PRIMARY KEY, meal_id TEXT NOT NULL, participant_id TEXT NOT NULL,
                    issuer_id TEXT NOT NULL, issue_id TEXT NOT NULL, created_at REAL NOT NULL,
                    expires REAL NOT NULL, consumed INTEGER NOT NULL DEFAULT 0,
                    revoked INTEGER NOT NULL DEFAULT 0, generation INTEGER NOT NULL,
                    UNIQUE(meal_id,issue_id),
                    FOREIGN KEY(meal_id,participant_id) REFERENCES participants(meal_id,id),
                    FOREIGN KEY(meal_id,issuer_id) REFERENCES participants(meal_id,id));
                CREATE TABLE IF NOT EXISTS participant_lifecycle (
                    meal_id TEXT NOT NULL, participant_id TEXT NOT NULL,
                    generation INTEGER NOT NULL DEFAULT 1,
                    PRIMARY KEY(meal_id,participant_id),
                    FOREIGN KEY(meal_id,participant_id) REFERENCES participants(meal_id,id));
                CREATE TABLE IF NOT EXISTS notion_exports (
                    meal_id TEXT NOT NULL REFERENCES meals(id),
                    finalized_revision INTEGER NOT NULL,
                    page_id TEXT NOT NULL,
                    page_url TEXT NOT NULL,
                    exported_at REAL NOT NULL,
                    export_digest TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'completed',
                    public_url TEXT,
                    PRIMARY KEY(meal_id, finalized_revision));
                CREATE TABLE IF NOT EXISTS receipt_photos (
                    meal_id TEXT PRIMARY KEY REFERENCES meals(id) ON DELETE CASCADE,
                    filename TEXT NOT NULL,
                    content_type TEXT NOT NULL,
                    byte_size INTEGER NOT NULL,
                    sha256 TEXT NOT NULL,
                    width INTEGER NOT NULL,
                    height INTEGER NOT NULL,
                    uploaded_at REAL NOT NULL,
                    uploaded_by TEXT NOT NULL,
                    share_with_diners INTEGER NOT NULL DEFAULT 0,
                    FOREIGN KEY(meal_id, uploaded_by) REFERENCES participants(meal_id, id));
                CREATE TABLE IF NOT EXISTS join_requests (
                    id TEXT PRIMARY KEY,
                    meal_id TEXT NOT NULL,
                    participant_id TEXT NOT NULL,
                    display_name TEXT NOT NULL,
                    verifier BLOB NOT NULL,
                    status TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    expires REAL NOT NULL,
                    FOREIGN KEY(meal_id,participant_id) REFERENCES participants(meal_id,id),
                    FOREIGN KEY(meal_id) REFERENCES meals(id) ON DELETE CASCADE);
                CREATE INDEX IF NOT EXISTS idx_join_requests_meal_status ON join_requests (meal_id, status);
                CREATE TABLE IF NOT EXISTS organizer_claims (
                    verifier BLOB PRIMARY KEY,
                    meal_id TEXT NOT NULL,
                    issuer_id TEXT NOT NULL,
                    issue_id TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    expires REAL NOT NULL,
                    consumed INTEGER NOT NULL DEFAULT 0,
                    revoked INTEGER NOT NULL DEFAULT 0,
                    generation INTEGER NOT NULL,
                    UNIQUE(meal_id, issue_id),
                    FOREIGN KEY(meal_id) REFERENCES meals(id) ON DELETE CASCADE);
                CREATE INDEX IF NOT EXISTS idx_organizer_claims_meal_status ON organizer_claims (meal_id, consumed, revoked);
                CREATE TABLE IF NOT EXISTS payment_simulations (
                    integration_id TEXT NOT NULL, meal_id TEXT NOT NULL,
                    finalize_actor_id TEXT NOT NULL, finalize_command_id TEXT NOT NULL,
                    participant_id TEXT NOT NULL, purpose_version TEXT NOT NULL,
                    client_reference TEXT NOT NULL, basis BLOB NOT NULL,
                    payment_id TEXT, payment_version INTEGER, payment_status TEXT,
                    payment_updated_at TEXT, observed_at REAL,
                    outcome TEXT NOT NULL, retry_after INTEGER,
                    PRIMARY KEY(integration_id,meal_id,finalize_actor_id,finalize_command_id,participant_id,purpose_version),
                    UNIQUE(integration_id,client_reference),
                    FOREIGN KEY(meal_id,participant_id) REFERENCES participants(meal_id,id));
                -- Additive, nonfinancial: KaiPay's signed simulated-payment callbacks, kept as evidence.
                -- No meal_id: an event can arrive before its payment is known here, or for another payment.
                CREATE TABLE IF NOT EXISTS payment_simulation_events (
                    merchant_id TEXT NOT NULL, event_id TEXT NOT NULL, type TEXT NOT NULL,
                    payment_id TEXT, status TEXT, amount_cents INTEGER, currency TEXT,
                    occurred_at TEXT NOT NULL, received_at REAL NOT NULL, body_sha256 TEXT NOT NULL,
                    PRIMARY KEY(merchant_id,event_id));
                CREATE INDEX IF NOT EXISTS idx_payment_simulation_events_payment ON payment_simulation_events (payment_id);
                -- Additive, nonfinancial: an experimental synthetic checkout demo intent.
                CREATE TABLE IF NOT EXISTS checkout_demos (
                    meal_id TEXT NOT NULL REFERENCES meals(id) ON DELETE CASCADE,
                    attempt INTEGER NOT NULL CHECK(attempt >= 1),
                    finalize_actor_id TEXT NOT NULL, finalize_command_id TEXT NOT NULL,
                    sender_id TEXT NOT NULL, receiver_id TEXT NOT NULL,
                    amount_sen INTEGER NOT NULL CHECK(amount_sen >= 1),
                    reference TEXT NOT NULL UNIQUE,
                    initiated_by TEXT NOT NULL, created_at REAL NOT NULL,
                    state TEXT NOT NULL CHECK(state IN ('REQUEST_UNKNOWN','NOT_CREATED','OBSERVED',
                        'REFERENCE_LOST','CONFLICT','UNEXPECTED_STATUS')),
                    not_created_reason TEXT, dispatch_count INTEGER NOT NULL DEFAULT 0,
                    checkout_id TEXT, bridge_status TEXT, evidence TEXT, revision INTEGER,
                    bridge_created_at TEXT, expires_at TEXT, review_expires_at TEXT, observed_at REAL,
                    PRIMARY KEY(meal_id, attempt));
                -- Additive, nonfinancial: the sen offset frozen with a multi-diner observed
                -- checkout demo intent. Written only with SETTLETABLE_CHECKOUT_DEMO_OBSERVED_MULTI.
                CREATE TABLE IF NOT EXISTS checkout_demo_offsets (
                    meal_id TEXT NOT NULL, attempt INTEGER NOT NULL,
                    offset_sen INTEGER NOT NULL CHECK(offset_sen BETWEEN 0 AND 9),
                    PRIMARY KEY(meal_id, attempt),
                    FOREIGN KEY(meal_id, attempt) REFERENCES checkout_demos(meal_id, attempt) ON DELETE CASCADE);
                -- Additive, nonfinancial: how many payments of an amount the organizer's phone has seen
                -- (payback mode, payment_watch.py). A count never confirms a payment.
                CREATE TABLE IF NOT EXISTS payment_watches (
                    meal_id TEXT NOT NULL REFERENCES meals(id) ON DELETE CASCADE,
                    amount_sen INTEGER NOT NULL CHECK(amount_sen >= 1),
                    round INTEGER NOT NULL CHECK(round >= 1),
                    receiver_id TEXT NOT NULL,
                    reference TEXT NOT NULL UNIQUE,
                    asked_at REAL NOT NULL,
                    state TEXT NOT NULL CHECK(state IN ('ASKED','REFUSED','WATCHING','ENDED','STOPPED')),
                    reason TEXT, watch_id TEXT, started_at TEXT, ends_at TEXT,
                    seen INTEGER, unclear INTEGER, checked_at REAL,
                    PRIMARY KEY(meal_id, amount_sen, round));
                CREATE TABLE IF NOT EXISTS payer_contributions (
                    meal_id TEXT NOT NULL REFERENCES meals(id) ON DELETE CASCADE,
                    contribution_id TEXT NOT NULL,
                    command_id TEXT NOT NULL,
                    participant_id TEXT NOT NULL,
                    amount_sen INTEGER NOT NULL CHECK (amount_sen >= 1 AND amount_sen <= 1000000000),
                    payment_method TEXT CHECK (payment_method IN ('cash', 'card', 'ewallet', 'bank_transfer', 'other') OR payment_method IS NULL),
                    created_at REAL NOT NULL,
                    created_by TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'reversed')),
                    reversed_at REAL,
                    reversed_by TEXT,
                    reversal_command_id TEXT,
                    reversal_reason TEXT,
                    PRIMARY KEY(meal_id, contribution_id),
                    UNIQUE(meal_id, command_id),
                    FOREIGN KEY(meal_id, participant_id) REFERENCES participants(meal_id, id),
                    FOREIGN KEY(meal_id, created_by) REFERENCES participants(meal_id, id),
                    FOREIGN KEY(meal_id, reversed_by) REFERENCES participants(meal_id, id));
                CREATE INDEX IF NOT EXISTS idx_payer_contributions_status ON payer_contributions(meal_id, status);
                CREATE TRIGGER IF NOT EXISTS prevent_payer_contributions_delete
                BEFORE DELETE ON payer_contributions
                BEGIN
                    SELECT RAISE(FAIL, 'payer_contributions rows cannot be deleted');
                END;
                CREATE TRIGGER IF NOT EXISTS prevent_payer_contributions_tamper
                BEFORE UPDATE ON payer_contributions
                FOR EACH ROW
                BEGIN
                    SELECT CASE
                        WHEN OLD.status != 'active' THEN
                            RAISE(FAIL, 'cannot modify inactive contribution')
                        WHEN NEW.status != 'reversed' THEN
                            RAISE(FAIL, 'invalid status transition')
                        WHEN NEW.meal_id != OLD.meal_id OR NEW.contribution_id != OLD.contribution_id
                          OR NEW.command_id != OLD.command_id OR NEW.participant_id != OLD.participant_id
                          OR NEW.amount_sen != OLD.amount_sen OR NEW.created_at != OLD.created_at
                          OR NEW.created_by != OLD.created_by OR (NEW.payment_method IS NOT OLD.payment_method) THEN
                            RAISE(FAIL, 'immutable contribution columns cannot be modified')
                    END;
                END;
                CREATE TABLE IF NOT EXISTS peer_transfers (
                    meal_id TEXT NOT NULL REFERENCES meals(id) ON DELETE CASCADE,
                    transfer_id TEXT NOT NULL,
                    command_id TEXT NOT NULL,
                    sender_id TEXT NOT NULL,
                    receiver_id TEXT NOT NULL,
                    amount_sen INTEGER NOT NULL CHECK (amount_sen >= 1 AND amount_sen <= 1000000000),
                    note TEXT,
                    created_at REAL NOT NULL,
                    created_by TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'confirmed' CHECK (status IN ('confirmed', 'reversed')),
                    reversed_at REAL,
                    reversed_by TEXT,
                    reversal_command_id TEXT,
                    reversal_reason TEXT,
                    PRIMARY KEY(meal_id, transfer_id),
                    UNIQUE(meal_id, command_id),
                    CHECK(sender_id != receiver_id),
                    FOREIGN KEY(meal_id, sender_id) REFERENCES participants(meal_id, id),
                    FOREIGN KEY(meal_id, receiver_id) REFERENCES participants(meal_id, id),
                    FOREIGN KEY(meal_id, created_by) REFERENCES participants(meal_id, id),
                    FOREIGN KEY(meal_id, reversed_by) REFERENCES participants(meal_id, id));
                CREATE INDEX IF NOT EXISTS idx_peer_transfers_status ON peer_transfers(meal_id, status);
                CREATE TRIGGER IF NOT EXISTS prevent_peer_transfers_delete
                BEFORE DELETE ON peer_transfers
                BEGIN
                    SELECT RAISE(FAIL, 'peer_transfers rows cannot be deleted');
                END;
                CREATE TRIGGER IF NOT EXISTS prevent_peer_transfers_tamper
                BEFORE UPDATE ON peer_transfers
                FOR EACH ROW
                BEGIN
                    SELECT CASE
                        WHEN OLD.status != 'confirmed' THEN
                            RAISE(FAIL, 'cannot modify inactive transfer')
                        WHEN NEW.status != 'reversed' THEN
                            RAISE(FAIL, 'invalid status transition')
                        WHEN NEW.meal_id != OLD.meal_id OR NEW.transfer_id != OLD.transfer_id
                          OR NEW.command_id != OLD.command_id OR NEW.sender_id != OLD.sender_id
                          OR NEW.receiver_id != OLD.receiver_id OR NEW.amount_sen != OLD.amount_sen
                          OR NEW.created_at != OLD.created_at OR NEW.created_by != OLD.created_by
                          OR (NEW.note IS NOT OLD.note) THEN
                            RAISE(FAIL, 'immutable transfer columns cannot be modified')
                    END;
                END;
                CREATE TABLE IF NOT EXISTS pending_contributions (
                    meal_id TEXT NOT NULL REFERENCES meals(id) ON DELETE CASCADE,
                    report_id TEXT NOT NULL,
                    command_id TEXT NOT NULL,
                    participant_id TEXT NOT NULL,
                    amount_sen INTEGER NOT NULL CHECK (amount_sen >= 1 AND amount_sen <= 1000000000),
                    payment_method TEXT CHECK (payment_method IN ('cash', 'card', 'ewallet', 'bank_transfer', 'other') OR payment_method IS NULL),
                    created_at REAL NOT NULL,
                    created_by TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'confirmed', 'declined', 'cancelled')),
                    resolved_at REAL,
                    resolved_by TEXT,
                    rejection_reason TEXT,
                    contribution_id TEXT,
                    PRIMARY KEY(meal_id, report_id),
                    UNIQUE(meal_id, command_id),
                    FOREIGN KEY(meal_id, participant_id) REFERENCES participants(meal_id, id),
                    FOREIGN KEY(meal_id, created_by) REFERENCES participants(meal_id, id),
                    FOREIGN KEY(meal_id, resolved_by) REFERENCES participants(meal_id, id));
                CREATE INDEX IF NOT EXISTS idx_pending_contributions_status ON pending_contributions(meal_id, status);
                CREATE TRIGGER IF NOT EXISTS prevent_pending_contributions_delete
                BEFORE DELETE ON pending_contributions
                BEGIN
                    SELECT RAISE(FAIL, 'pending_contributions rows cannot be deleted');
                END;
                CREATE TRIGGER IF NOT EXISTS prevent_pending_contributions_tamper
                BEFORE UPDATE ON pending_contributions
                FOR EACH ROW
                BEGIN
                    SELECT CASE
                        WHEN OLD.status != 'pending' THEN
                            RAISE(FAIL, 'cannot modify resolved pending contribution')
                        WHEN NEW.status NOT IN ('confirmed', 'declined', 'cancelled') THEN
                            RAISE(FAIL, 'invalid status transition')
                        WHEN NEW.meal_id != OLD.meal_id OR NEW.report_id != OLD.report_id
                          OR NEW.command_id != OLD.command_id OR NEW.participant_id != OLD.participant_id
                          OR NEW.amount_sen != OLD.amount_sen OR NEW.created_at != OLD.created_at
                          OR NEW.created_by != OLD.created_by OR (NEW.payment_method IS NOT OLD.payment_method) THEN
                            RAISE(FAIL, 'immutable pending contribution columns cannot be modified')
                    END;
                END;
                CREATE TABLE IF NOT EXISTS pending_transfers (
                    meal_id TEXT NOT NULL REFERENCES meals(id) ON DELETE CASCADE,
                    report_id TEXT NOT NULL,
                    command_id TEXT NOT NULL,
                    sender_id TEXT NOT NULL,
                    receiver_id TEXT NOT NULL,
                    amount_sen INTEGER NOT NULL CHECK (amount_sen >= 1 AND amount_sen <= 1000000000),
                    note TEXT,
                    created_at REAL NOT NULL,
                    created_by TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'confirmed', 'declined', 'cancelled')),
                    resolved_at REAL,
                    resolved_by TEXT,
                    rejection_reason TEXT,
                    transfer_id TEXT,
                    PRIMARY KEY(meal_id, report_id),
                    UNIQUE(meal_id, command_id),
                    CHECK(sender_id != receiver_id),
                    FOREIGN KEY(meal_id, sender_id) REFERENCES participants(meal_id, id),
                    FOREIGN KEY(meal_id, receiver_id) REFERENCES participants(meal_id, id),
                    FOREIGN KEY(meal_id, created_by) REFERENCES participants(meal_id, id),
                    FOREIGN KEY(meal_id, resolved_by) REFERENCES participants(meal_id, id));
                CREATE INDEX IF NOT EXISTS idx_pending_transfers_status ON pending_transfers(meal_id, status);
                CREATE TABLE IF NOT EXISTS payment_details (
                    meal_id TEXT NOT NULL REFERENCES meals(id) ON DELETE CASCADE,
                    participant_id TEXT NOT NULL,
                    label TEXT,
                    account TEXT,
                    updated_at REAL NOT NULL,
                    qr_type TEXT,
                    qr_sha256 TEXT,
                    qr_image BLOB,
                    PRIMARY KEY(meal_id, participant_id),
                    CHECK(account IS NOT NULL OR qr_image IS NOT NULL),
                    CHECK((qr_image IS NULL) = (qr_type IS NULL) AND (qr_image IS NULL) = (qr_sha256 IS NULL)),
                    FOREIGN KEY(meal_id, participant_id) REFERENCES participants(meal_id, id));
                CREATE TABLE IF NOT EXISTS transfer_screenshots (
                    meal_id TEXT NOT NULL REFERENCES meals(id) ON DELETE CASCADE,
                    report_id TEXT NOT NULL,
                    updated_at REAL NOT NULL,
                    image_type TEXT NOT NULL,
                    image_sha256 TEXT NOT NULL,
                    image BLOB NOT NULL,
                    PRIMARY KEY(meal_id, report_id),
                    FOREIGN KEY(meal_id, report_id) REFERENCES pending_transfers(meal_id, report_id));
                CREATE TRIGGER IF NOT EXISTS delete_resolved_transfer_screenshot
                AFTER UPDATE ON pending_transfers
                WHEN NEW.status != 'pending'
                BEGIN
                    DELETE FROM transfer_screenshots WHERE meal_id=NEW.meal_id AND report_id=NEW.report_id;
                END;
                CREATE TRIGGER IF NOT EXISTS prevent_pending_transfers_delete
                BEFORE DELETE ON pending_transfers
                BEGIN
                    SELECT RAISE(FAIL, 'pending_transfers rows cannot be deleted');
                END;
                CREATE TRIGGER IF NOT EXISTS prevent_pending_transfers_tamper
                BEFORE UPDATE ON pending_transfers
                FOR EACH ROW
                BEGIN
                    SELECT CASE
                        WHEN OLD.status != 'pending' THEN
                            RAISE(FAIL, 'cannot modify resolved pending transfer')
                        WHEN NEW.status NOT IN ('confirmed', 'declined', 'cancelled') THEN
                            RAISE(FAIL, 'invalid status transition')
                        WHEN NEW.meal_id != OLD.meal_id OR NEW.report_id != OLD.report_id
                          OR NEW.command_id != OLD.command_id OR NEW.sender_id != OLD.sender_id
                          OR NEW.receiver_id != OLD.receiver_id OR NEW.amount_sen != OLD.amount_sen
                          OR NEW.created_at != OLD.created_at OR NEW.created_by != OLD.created_by
                          OR (NEW.note IS NOT OLD.note) THEN
                            RAISE(FAIL, 'immutable pending transfer columns cannot be modified')
                    END;
                END;
            ''')
            try:
                self._db.execute('ALTER TABLE notion_exports ADD COLUMN public_url TEXT')
            except sqlite3.OperationalError:
                pass
            try:
                self._db.execute('ALTER TABLE receipt_photos ADD COLUMN share_with_diners INTEGER NOT NULL DEFAULT 0')
            except sqlite3.OperationalError:
                pass
            self._db.executescript(_ACCOUNT_SCHEMA)
            try:
                self._db.execute('ALTER TABLE account_passwords ADD COLUMN version INTEGER NOT NULL DEFAULT 1')
            except sqlite3.OperationalError:
                pass
            self._add_column_once('account_sessions', 'device_label', 'TEXT')
        except sqlite3.Error:
            self.close()
            raise AuthorityError('storage_error') from None

    def _add_column_once(self, table, column, definition):
        """Add a column unless it exists. Another connection may add it at the same moment
        (each server thread opens its own Authority), so a failed ALTER is fine exactly when
        the column is there afterwards; any other failure (a locked database) still fails
        startup rather than leaving writes aimed at a missing column."""
        def present():
            return column in {row[1] for row in self._db.execute(f'PRAGMA table_info({table})')}

        if present():
            return
        try:
            self._db.execute(f'ALTER TABLE {table} ADD COLUMN {column} {definition}')
        except sqlite3.OperationalError:
            if not present():
                raise

    def close(self):
        if self._db is not None:
            connection, self._db = self._db, None
            try:
                connection.close()
            except Exception:
                pass
        if getattr(self, '_temp_storage_dir', None) is not None:
            try:
                self._temp_storage_dir.cleanup()
            except Exception:
                pass
            self._temp_storage_dir = None

    def _now(self):
        try:
            value = self._clock()
        except Exception:
            raise AuthorityError('storage_error') from None
        _require(type(value) in (int, float) and math.isfinite(value)
                 and abs(value) <= 1_000_000_000_000, 'storage_error')
        return value

    def _hook(self, stage):
        if self._failure_hook is not None:
            try:
                self._failure_hook(stage)
            except Exception:
                # Dependency failures must not impersonate domain rejections.
                raise RuntimeError('dependency_failure') from None

    def _rollback(self):
        try:
            if self._db is not None and self._db.in_transaction:
                self._db.execute('ROLLBACK')
        except Exception:
            # An unconfirmed transaction must never be reused after cleanup fails.
            self.close()

    def _storage_failure(self, error):
        self._rollback()
        sqlite_code = getattr(error, 'sqlite_errorcode', 0)
        code = 'busy' if type(sqlite_code) is int and sqlite_code & 255 in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) else 'storage_error'
        raise AuthorityError(code) from None

    def _issue_organizer_claim_in_tx(self, meal_id, organizer_id, *, claim_ttl=604800, issue_id=None, issuer_id=None):
        if issue_id is None:
            issue_id = f'claim-{secrets.token_urlsafe(16)}'
        token = secrets.token_urlsafe(32)
        claim_verifier = _organizer_claim_verifier(token)
        now = self._now()
        expires = now + claim_ttl
        actor = issuer_id or organizer_id

        # Invalidate prior active unconsumed claims for this meal
        self._db.execute(
            'UPDATE organizer_claims SET revoked=1 WHERE meal_id=? AND consumed=0 AND revoked=0 AND expires>?',
            (meal_id, now)
        )

        cur = self._db.execute('SELECT COALESCE(MAX(generation), 0) + 1 FROM organizer_claims WHERE meal_id=?', (meal_id,))
        gen = cur.fetchone()[0]

        self._db.execute(
            '''INSERT INTO organizer_claims (verifier, meal_id, issuer_id, issue_id, created_at, expires, consumed, revoked, generation)
               VALUES (?, ?, ?, ?, ?, ?, 0, 0, ?)''',
            (claim_verifier, meal_id, actor, issue_id, now, expires, gen)
        )
        return OrganizerClaimGrant(meal_id, token, expires, issue_id)

    def bootstrap(self, meal_id, participants, *, session_ttl=3600, max_total_meals=None, max_meals_per_day=None,
                  account=None):
        account_verifier = None if account is None else _account_verifier(account)
        _id(meal_id)
        _tuple(participants, 100, 1)
        seen = set()
        for person in participants:
            _require(type(person) is Participant)
            _id(person.id)
            _text(person.name, 80)
            _require(type(person.organizer) is bool and person.id not in seen)
            seen.add(person.id)
        _require(sum(p.organizer for p in participants) == 1)
        _require(type(session_ttl) is int and 1 <= session_ttl <= 2592000)
        state = {'revision': 0, 'financial_revision': 0, 'receipt': None,
                 'item_revisions': {}, 'claims': [], 'review': None,
                 'calculation': None, 'retired_ids': [], 'finalized_revision': None}
        committed = False
        commit_attempted = False
        try:
            grants = tuple(SessionGrant(p.id, secrets.token_urlsafe(32)) for p in participants)
            _require(self._db is not None, 'storage_error')
            self._db.execute('BEGIN IMMEDIATE')

            # ACID transactional capacity checks
            if max_total_meals is not None:
                current_total = self._db.execute('SELECT COUNT(*) FROM meals').fetchone()[0]
                _require(current_total < max_total_meals, 'capacity_exceeded')
            if max_meals_per_day is not None:
                cutoff_day = self._now() - 86400.0
                daily_total = self._db.execute(
                    'SELECT COUNT(*) FROM organizer_claims WHERE generation=1 AND created_at >= ?',
                    (cutoff_day,)
                ).fetchone()[0]
                _require(daily_total < max_meals_per_day, 'daily_capacity_exceeded')

            _require(self._db.execute('SELECT 1 FROM meals WHERE id=?', (meal_id,)).fetchone() is None, 'meal_exists')
            self._db.execute('INSERT INTO meals VALUES (?,?)', (meal_id, _wire(state)))
            expires = self._now() + session_ttl
            org_person = next(p for p in participants if p.organizer)
            for person, grant in zip(participants, grants):
                self._db.execute('INSERT INTO participants VALUES (?,?,?,?,1)',
                                 (meal_id, person.id, person.name, int(person.organizer)))
                self._db.execute('INSERT INTO sessions VALUES (?,?,?,?,0)',
                                 (_verifier(grant.credential), meal_id, person.id, expires))
            if account_verifier is not None:
                # SPEC §3: the creator's account owns the organizer seat atomically.
                account_id = self._account_for_session(account_verifier)
                self._db.execute('''INSERT INTO account_meal_memberships
                    (account_id,meal_id,participant_id,associated_at,association_method,revoked)
                    VALUES (?,?,?,?,'creator',0)''', (account_id, meal_id, org_person.id, self._now()))
                self._audit('seat_linked', account_id, meal_id=meal_id, participant_id=org_person.id,
                            detail='creator')
            org_claim = self._issue_organizer_claim_in_tx(meal_id, org_person.id, claim_ttl=session_ttl)
            self._hook('after_state')
            self._hook('before_commit')
            commit_attempted = True
            self._db.execute('COMMIT')
            committed = True
            self._hook('after_commit')
            return BootstrapResult(meal_id, grants, org_claim)
        except AuthorityError:
            self._rollback()
            if committed:
                raise AuthorityError('commit_uncertain') from None
            raise
        except sqlite3.Error as error:
            try:
                transaction_open = self._db is not None and self._db.in_transaction
            except Exception:
                transaction_open = None
            if committed or (commit_attempted and transaction_open is not True):
                self._rollback()
                raise AuthorityError('commit_uncertain') from None
            self._storage_failure(error)
        except Exception:
            self._rollback()
            raise AuthorityError('commit_uncertain' if committed else 'storage_error') from None

    def meal_exists(self, meal_id):
        _id(meal_id)
        try:
            _require(self._db is not None, 'storage_error')
            row = self._db.execute('SELECT 1 FROM meals WHERE id=?', (meal_id,)).fetchone()
            return row is not None
        except AuthorityError:
            raise
        except sqlite3.Error as error:
            self._storage_failure(error)
        except Exception:
            raise AuthorityError('storage_error') from None

    def get_meals_count(self):
        try:
            _require(self._db is not None, 'storage_error')
            row = self._db.execute('SELECT COUNT(*) FROM meals').fetchone()
            return int(row[0]) if row else 0
        except AuthorityError:
            raise
        except sqlite3.Error as error:
            self._storage_failure(error)
        except Exception:
            raise AuthorityError('storage_error') from None

    def get_daily_meals_count(self, since_timestamp=None):
        try:
            _require(self._db is not None, 'storage_error')
            cutoff = since_timestamp if since_timestamp is not None else (self._now() - 86400.0)
            row = self._db.execute(
                'SELECT COUNT(*) FROM organizer_claims WHERE generation=1 AND created_at >= ?',
                (cutoff,)
            ).fetchone()
            return int(row[0]) if row else 0
        except AuthorityError:
            raise
        except sqlite3.Error as error:
            self._storage_failure(error)
        except Exception:
            raise AuthorityError('storage_error') from None

    def _authenticate(self, verifier, meal_id):
        if type(verifier) is _AccountVerifier:
            # SPEC I3: session, account status, membership and participant are all
            # checked in the caller's transaction; the role comes from participants.
            row = self._db.execute('''SELECT p.id,p.organizer FROM account_sessions s
                JOIN accounts a ON a.id=s.account_id
                JOIN account_meal_memberships m ON m.account_id=s.account_id
                    AND m.meal_id=? AND m.revoked=0
                JOIN participants p ON p.meal_id=m.meal_id AND p.id=m.participant_id
                WHERE s.verifier=? AND s.revoked=0 AND s.expires_at>? AND a.status='active'
                    AND p.active=1''',
                (meal_id, verifier.digest, self._now())).fetchone()
            _require(row is not None, 'invalid_session')
            return row
        _require(type(verifier) is bytes, 'invalid_session')
        row = self._db.execute('''SELECT p.id,p.organizer FROM sessions s
            JOIN participants p ON p.meal_id=s.meal_id AND p.id=s.participant_id
            WHERE s.verifier=? AND s.meal_id=? AND s.revoked=0 AND p.active=1 AND s.expires>?''',
            (verifier, meal_id, self._now())).fetchone()
        _require(row is not None, 'invalid_session')
        return row

    def snapshot(self, credential, meal_id):
        verifier = _verifier(credential)
        _id(meal_id)
        try:
            _require(self._db is not None, 'storage_error')
            self._db.execute('BEGIN')
            auth_user, is_organizer = self._authenticate(verifier, meal_id)
            state = json.loads(self._db.execute('SELECT state FROM meals WHERE id=?', (meal_id,)).fetchone()[0])
            people = self._db.execute('SELECT id,name,organizer,active FROM participants WHERE meal_id=? ORDER BY id', (meal_id,)).fetchall()
            inv_rows = self._db.execute('''SELECT participant_id,created_at,expires,consumed,revoked,issue_id
                FROM invitations WHERE meal_id=? ORDER BY participant_id,created_at,issue_id''', (meal_id,)).fetchall()
            invitations = tuple(InvitationRecord(r[0], r[1], r[2], bool(r[3]), bool(r[4]), r[5]) for r in inv_rows)
            join_requests = ()
            if is_organizer:
                now = self._now()
                jr_rows = self._db.execute('''SELECT id,participant_id,display_name,status,created_at,expires
                    FROM join_requests WHERE meal_id=? AND expires>? AND status IN ('pending', 'approved')
                    ORDER BY created_at DESC''', (meal_id, now)).fetchall()
                join_requests = tuple(JoinRequestRecord(r[0], r[1], r[2], r[3], r[4], r[5]) for r in jr_rows)
            photo_row = self._db.execute(
                'SELECT filename, content_type, byte_size, width, height, uploaded_at, share_with_diners FROM receipt_photos WHERE meal_id=?',
                (meal_id,)
            ).fetchone()
            has_receipt_photo = False
            receipt_photo = None
            receipt_photo_shared = False
            if photo_row:
                photo_path = (self.storage_dir / photo_row[0]).resolve()
                if photo_path.is_relative_to(self.storage_dir.resolve()) and photo_path.is_file():
                    has_receipt_photo = True
                    receipt_photo_shared = bool(photo_row[6])
                    receipt_photo = {
                        'filename': photo_row[0],
                        'content_type': photo_row[1],
                        'byte_size': photo_row[2],
                        'width': photo_row[3],
                        'height': photo_row[4],
                        'uploaded_at': photo_row[5],
                        'shared': receipt_photo_shared,
                    }
            finalized_revision = state.get('finalized_revision')
            if finalized_revision is None and state['calculation'] is not None:
                finalized_revision = state['revision']
            notion_export_status = None
            notion_public_url = None
            if finalized_revision is not None:
                notion_row = self._db.execute(
                    'SELECT status, exported_at, public_url FROM notion_exports WHERE meal_id=? AND finalized_revision=?',
                    (meal_id, finalized_revision)
                ).fetchone()
                if notion_row:
                    notion_status = notion_row[0]
                    if notion_status == 'in_progress' and (self._now() - notion_row[1]) > 75.0:
                        notion_status = 'failed'
                    notion_export_status = notion_status
                    notion_public_url = notion_row[2]
            contributions = ()
            funding = None
            transfers = ()
            settlement = None
            pending_contributions = ()
            pending_transfers = ()
            payment_details = ()
            transfer_screenshots = ()
            if state['calculation'] is not None:
                part_names = {p[0]: p[1] for p in people}
                active_set = {p[0] for p in people if p[3]}

                pcontrib_rows = self._db.execute('''
                    SELECT report_id, command_id, participant_id, amount_sen, payment_method,
                           created_at, created_by, status, resolved_at, resolved_by,
                           rejection_reason, contribution_id
                    FROM pending_contributions
                    WHERE meal_id=?
                    ORDER BY created_at ASC, report_id ASC
                ''', (meal_id,)).fetchall()
                pending_contributions = tuple(
                    PendingContributionRecord(
                        report_id=r[0], command_id=r[1], participant_id=r[2],
                        participant_name=part_names.get(r[2], r[2]), amount_sen=r[3],
                        payment_method=r[4], created_at=r[5], created_by=r[6],
                        created_by_name=part_names.get(r[6], r[6]), status=r[7],
                        resolved_at=r[8], resolved_by=r[9],
                        resolved_by_name=part_names.get(r[9], r[9]) if r[9] else None,
                        rejection_reason=r[10], contribution_id=r[11],
                    ) for r in pcontrib_rows
                )
                confirmed_pcontribs = {p.contribution_id: p for p in pending_contributions if p.status == 'confirmed' and p.contribution_id}

                contrib_rows = self._db.execute('''
                    SELECT contribution_id, command_id, participant_id, amount_sen, payment_method,
                           created_at, created_by, status, reversed_at, reversed_by,
                           reversal_command_id, reversal_reason
                    FROM payer_contributions
                    WHERE meal_id=?
                    ORDER BY created_at ASC, contribution_id ASC
                ''', (meal_id,)).fetchall()
                contrib_records = []
                for r in contrib_rows:
                    cid = r[0]
                    p_rec = confirmed_pcontribs.get(cid)
                    contrib_records.append(
                        PayerContributionRecord(
                            contribution_id=cid,
                            command_id=r[1],
                            participant_id=r[2],
                            participant_name=part_names.get(r[2], r[2]),
                            amount_sen=r[3],
                            payment_method=r[4],
                            created_at=r[5],
                            created_by=r[6],
                            status=r[7],
                            reversed_at=r[8],
                            reversed_by=r[9],
                            reversal_command_id=r[10],
                            reversal_reason=r[11],
                            reported_by=p_rec.created_by if p_rec else None,
                            reported_by_name=p_rec.created_by_name if p_rec else None,
                            confirmed_by=p_rec.resolved_by if p_rec else None,
                            confirmed_by_name=p_rec.resolved_by_name if p_rec else None,
                        )
                    )
                contributions = tuple(contrib_records)
                calc_consumption = [(p['participant_id'], p['sen']) for p in state['calculation']['consumption']]
                receipt_total = state['receipt']['total_sen']
                funding, net_balances = compute_net_balances(
                    consumption_records=calc_consumption,
                    participant_names=part_names,
                    active_participants=active_set,
                    active_contributions=contrib_records,
                    receipt_total_sen=receipt_total,
                )

                pxfer_rows = self._db.execute('''
                    SELECT report_id, command_id, sender_id, receiver_id, amount_sen,
                           note, created_at, created_by, status, resolved_at, resolved_by,
                           rejection_reason, transfer_id
                    FROM pending_transfers
                    WHERE meal_id=?
                    ORDER BY created_at ASC, report_id ASC
                ''', (meal_id,)).fetchall()
                pending_transfers = tuple(
                    PendingTransferRecord(
                        report_id=r[0], command_id=r[1], sender_id=r[2],
                        sender_name=part_names.get(r[2], r[2]), receiver_id=r[3],
                        receiver_name=part_names.get(r[3], r[3]), amount_sen=r[4],
                        note=r[5], created_at=r[6], created_by=r[7], status=r[8],
                        resolved_at=r[9], resolved_by=r[10],
                        resolved_by_name=part_names.get(r[10], r[10]) if r[10] else None,
                        rejection_reason=r[11], transfer_id=r[12],
                    ) for r in pxfer_rows
                )
                confirmed_pxfers = {p.transfer_id: p for p in pending_transfers if p.status == 'confirmed' and p.transfer_id}

                xfer_rows = self._db.execute('''
                    SELECT transfer_id, command_id, sender_id, receiver_id, amount_sen,
                           note, created_at, created_by, status, reversed_at, reversed_by,
                           reversal_command_id, reversal_reason
                    FROM peer_transfers
                    WHERE meal_id=?
                    ORDER BY created_at ASC, transfer_id ASC
                ''', (meal_id,)).fetchall()
                xfer_records = []
                for r in xfer_rows:
                    xid = r[0]
                    p_rec = confirmed_pxfers.get(xid)
                    xfer_records.append(
                        PeerTransferRecord(
                            transfer_id=xid,
                            command_id=r[1],
                            sender_id=r[2],
                            receiver_id=r[3],
                            amount_sen=r[4],
                            note=r[5],
                            created_at=r[6],
                            created_by=r[7],
                            status=r[8],
                            reversed_at=r[9],
                            reversed_by=r[10],
                            reversal_command_id=r[11],
                            reversal_reason=r[12],
                            reported_by=p_rec.created_by if p_rec else None,
                            reported_by_name=p_rec.sender_name if p_rec else None,
                            confirmed_by=p_rec.resolved_by if p_rec else None,
                            confirmed_by_name=p_rec.resolved_by_name if p_rec else None,
                        )
                    )
                transfers = tuple(xfer_records)
                settlement = compute_settlement(
                    base_net_balances=net_balances,
                    transfers=transfers,
                    unfunded_sen=funding.unfunded_sen,
                )
                payment_details = self._readable_payment_details(meal_id, auth_user, settlement)
                transfer_screenshots = self._readable_transfer_screenshots(meal_id, auth_user)
            result = DraftSnapshot(meal_id, state['revision'], state['financial_revision'],
                                   _receipt_digest(state['receipt']), _decode_receipt(state['receipt']),
                                   tuple(ItemState(i, revision) for i, revision in sorted(state['item_revisions'].items())),
                                   _claims(state), None if state['review'] is None else ReviewRecord(**state['review']),
                                   _decode_calculation(state['calculation']), state['calculation'] is not None,
                                   self._issues(state),
                                   tuple(Participant(p[0], p[1], bool(p[2])) for p in people),
                                   tuple(p[0] for p in people if not p[3]),
                                   invitations,
                                   join_requests,
                                   has_receipt_photo,
                                   receipt_photo,
                                   finalized_revision,
                                   funding,
                                   contributions,
                                   transfers,
                                   settlement,
                                   receipt_photo_shared,
                                   notion_export_status,
                                   notion_public_url,
                                   pending_contributions,
                                   pending_transfers,
                                   payment_details,
                                   transfer_screenshots)
            self._db.execute('COMMIT')
            return result
        except AuthorityError:
            self._rollback()
            raise
        except sqlite3.Error as error:
            self._storage_failure(error)
        except Exception:
            self._rollback()
            raise AuthorityError('storage_error') from None

    def issue_invitation(self, organizer_credential, meal_id, participant_id, *, invite_ttl=86400, issue_id=None):
        verifier = _verifier(organizer_credential)
        _id(meal_id)
        _id(participant_id)
        _require(type(invite_ttl) is int and 1 <= invite_ttl <= 2592000)
        if issue_id is not None:
            _id(issue_id)
        committed = False
        commit_attempted = False
        try:
            if issue_id is None:
                issue_id = f'inv-{secrets.token_urlsafe(16)}'
            token = secrets.token_urlsafe(32)
            inv_verifier = _invitation_verifier(token)
            _require(self._db is not None, 'storage_error')
            self._db.execute('BEGIN IMMEDIATE')
            actor, organizer = self._authenticate(verifier, meal_id)
            _require(bool(organizer), 'forbidden')
            existing_issue = self._db.execute('SELECT 1 FROM invitations WHERE meal_id=? AND issue_id=?',
                                              (meal_id, issue_id)).fetchone()
            _require(existing_issue is None, 'command_conflict')
            target = self._db.execute('SELECT organizer,active FROM participants WHERE meal_id=? AND id=?',
                                      (meal_id, participant_id)).fetchone()
            _require(target is not None and not target[0] and target[1] == 1, 'forbidden')
            now = self._now()
            expires = now + invite_ttl
            gen_row = self._db.execute('SELECT generation FROM participant_lifecycle WHERE meal_id=? AND participant_id=?',
                                       (meal_id, participant_id)).fetchone()
            current_gen = 1 if gen_row is None else gen_row[0]
            _require(current_gen < 64, 'resource_limit')
            active_inv = self._db.execute('''SELECT 1 FROM invitations
                WHERE meal_id=? AND participant_id=? AND revoked=0 AND consumed=0 AND expires>?''',
                (meal_id, participant_id, now)).fetchone()
            _require(active_inv is None, 'active_invitation_exists')
            next_gen = current_gen + 1
            self._db.execute('''INSERT INTO participant_lifecycle (meal_id,participant_id,generation)
                VALUES (?,?,?) ON CONFLICT(meal_id,participant_id) DO UPDATE SET generation=?''',
                (meal_id, participant_id, next_gen, next_gen))
            self._db.execute('''INSERT INTO invitations (verifier,meal_id,participant_id,issuer_id,issue_id,created_at,expires,consumed,revoked,generation)
                VALUES (?,?,?,?,?,?,?,0,0,?)''',
                (inv_verifier, meal_id, participant_id, actor, issue_id, now, expires, next_gen))
            state = json.loads(self._db.execute('SELECT state FROM meals WHERE id=?', (meal_id,)).fetchone()[0])
            state['revision'] += 1
            _revision(state['revision'])
            self._db.execute('UPDATE meals SET state=? WHERE id=?', (_wire(state), meal_id))
            self._hook('before_commit')
            commit_attempted = True
            self._db.execute('COMMIT')
            committed = True
            self._hook('after_commit')
            return InvitationGrant(meal_id, participant_id, token, expires)
        except AuthorityError:
            self._rollback()
            if committed:
                raise AuthorityError('commit_uncertain') from None
            raise
        except sqlite3.Error as error:
            try:
                transaction_open = self._db is not None and self._db.in_transaction
            except Exception:
                transaction_open = None
            uncertain = committed or (commit_attempted and transaction_open is not True)
            if uncertain:
                self._rollback()
                raise AuthorityError('commit_uncertain') from None
            self._storage_failure(error)
        except Exception:
            self._rollback()
            raise AuthorityError('commit_uncertain' if committed else 'storage_error') from None

    def inspect_invitation(self, token):
        try:
            inv_verifier = _invitation_verifier(token)
        except AuthorityError:
            return InvitationInspection(valid=False, reason='invalid_token')

        try:
            _require(self._db is not None, 'storage_error')
            self._db.execute('BEGIN')
            now = self._now()
            row = self._db.execute('''
                SELECT i.meal_id, i.participant_id, i.expires, i.consumed, i.revoked, p.name, p.active
                FROM invitations i
                JOIN participants p ON p.meal_id = i.meal_id AND p.id = i.participant_id
                WHERE i.verifier = ?
            ''', (inv_verifier,)).fetchone()
            self._db.execute('COMMIT')
            if row is None:
                return InvitationInspection(valid=False, reason='not_found')
            meal_id, part_id, expires, consumed, revoked, name, active = row
            if not active or revoked:
                return InvitationInspection(valid=False, meal_id=meal_id, participant_name=name, expires=expires, reason='revoked')
            if consumed:
                return InvitationInspection(valid=False, meal_id=meal_id, participant_name=name, expires=expires, reason='consumed')
            if expires <= now:
                return InvitationInspection(valid=False, meal_id=meal_id, participant_name=name, expires=expires, reason='expired')
            return InvitationInspection(valid=True, meal_id=meal_id, participant_name=name, expires=expires)
        except Exception:
            self._rollback()
            raise AuthorityError('storage_error') from None

    def issue_organizer_claim(self, meal_id, *, claim_ttl=604800, issue_id=None):
        """Host/Administrative issuance of an organizer claim link without requiring existing session."""
        _id(meal_id)
        _require(type(claim_ttl) is int and 1 <= claim_ttl <= 2592000)
        if issue_id is not None:
            _id(issue_id)
        try:
            _require(self._db is not None, 'storage_error')
            self._db.execute('BEGIN IMMEDIATE')
            meal_row = self._db.execute('SELECT 1 FROM meals WHERE id=?', (meal_id,)).fetchone()
            _require(meal_row is not None, 'meal_not_found')
            org_row = self._db.execute(
                'SELECT id FROM participants WHERE meal_id=? AND organizer=1 AND active=1',
                (meal_id,)
            ).fetchone()
            _require(org_row is not None, 'organizer_not_found')
            grant = self._issue_organizer_claim_in_tx(meal_id, org_row[0], claim_ttl=claim_ttl, issue_id=issue_id)
            self._db.execute('COMMIT')
            return grant
        except AuthorityError:
            self._rollback()
            raise
        except sqlite3.Error as error:
            self._storage_failure(error)
        except Exception:
            self._rollback()
            raise AuthorityError('storage_error') from None

    def issue_organizer_recovery(self, organizer_credential, meal_id, *, claim_ttl=604800, issue_id=None):
        """Active organizer generates a backup recovery link for themselves."""
        verifier = _verifier(organizer_credential)
        _id(meal_id)
        _require(type(claim_ttl) is int and 1 <= claim_ttl <= 2592000)
        if issue_id is not None:
            _id(issue_id)
        try:
            _require(self._db is not None, 'storage_error')
            self._db.execute('BEGIN IMMEDIATE')
            actor, is_organizer = self._authenticate(verifier, meal_id)
            _require(bool(is_organizer), 'forbidden')
            grant = self._issue_organizer_claim_in_tx(meal_id, actor, claim_ttl=claim_ttl, issue_id=issue_id, issuer_id=actor)
            self._db.execute('COMMIT')
            return grant
        except AuthorityError:
            self._rollback()
            raise
        except sqlite3.Error as error:
            self._storage_failure(error)
        except Exception:
            self._rollback()
            raise AuthorityError('storage_error') from None

    def inspect_organizer_claim(self, token):
        try:
            claim_verifier = _organizer_claim_verifier(token)
        except AuthorityError:
            return OrganizerClaimInspection(valid=False, reason='invalid_token')

        try:
            _require(self._db is not None, 'storage_error')
            self._db.execute('BEGIN')
            now = self._now()
            row = self._db.execute('''
                SELECT c.meal_id, c.expires, c.consumed, c.revoked, p.id, p.name, p.active
                FROM organizer_claims c
                JOIN participants p ON p.meal_id = c.meal_id AND p.organizer = 1
                WHERE c.verifier = ?
            ''', (claim_verifier,)).fetchone()
            self._db.execute('COMMIT')
            if row is None:
                return OrganizerClaimInspection(valid=False, reason='not_found')
            meal_id, expires, consumed, revoked, org_id, org_name, active = row
            if not active or revoked:
                return OrganizerClaimInspection(valid=False, meal_id=meal_id, organizer_id=org_id, organizer_name=org_name, expires=expires, reason='revoked')
            if consumed:
                return OrganizerClaimInspection(valid=False, meal_id=meal_id, organizer_id=org_id, organizer_name=org_name, expires=expires, reason='consumed')
            if expires <= now:
                return OrganizerClaimInspection(valid=False, meal_id=meal_id, organizer_id=org_id, organizer_name=org_name, expires=expires, reason='expired')
            return OrganizerClaimInspection(valid=True, meal_id=meal_id, organizer_id=org_id, organizer_name=org_name, expires=expires)
        except Exception:
            self._rollback()
            raise AuthorityError('storage_error') from None

    def claim_organizer_session(self, claim_token, meal_id, *, session_ttl=3600):
        claim_verifier = _organizer_claim_verifier(claim_token)
        _id(meal_id)
        _require(type(session_ttl) is int and 1 <= session_ttl <= 2592000)
        committed = False
        commit_attempted = False
        try:
            credential = secrets.token_urlsafe(32)
            sess_verifier = _verifier(credential)
            _require(self._db is not None, 'storage_error')
            self._db.execute('BEGIN IMMEDIATE')
            now = self._now()
            row = self._db.execute('''
                SELECT expires, consumed, revoked
                FROM organizer_claims
                WHERE verifier = ? AND meal_id = ?
            ''', (claim_verifier, meal_id)).fetchone()
            _require(row is not None, 'invalid_organizer_claim')
            expires, consumed, revoked = row
            _require(revoked == 0, 'organizer_claim_revoked')
            _require(consumed == 0, 'organizer_claim_consumed')
            _require(expires > now, 'organizer_claim_expired')

            org_row = self._db.execute(
                'SELECT id, active FROM participants WHERE meal_id=? AND organizer=1',
                (meal_id,)
            ).fetchone()
            _require(org_row is not None and org_row[1] == 1, 'organizer_not_found')
            organizer_id = org_row[0]

            # Mark claim consumed
            self._db.execute('UPDATE organizer_claims SET consumed=1 WHERE verifier=?', (claim_verifier,))

            # Issue or refresh organizer session
            sess_expires = now + session_ttl
            self._db.execute('''
                INSERT INTO sessions (verifier, meal_id, participant_id, expires, revoked)
                VALUES (?, ?, ?, ?, 0)
                ON CONFLICT(meal_id, participant_id) DO UPDATE SET verifier=?, expires=?, revoked=0
            ''', (sess_verifier, meal_id, organizer_id, sess_expires, sess_verifier, sess_expires))
            # SPEC I6: re-keying a seat evicts any account bound to it; the rightful
            # holder re-binds with the fresh guest session.
            self._revoke_account_membership(meal_id, organizer_id, 'seat_rekeyed')
            self._forget_seat_holder(meal_id, organizer_id)

            # Bump meal revision
            state = json.loads(self._db.execute('SELECT state FROM meals WHERE id=?', (meal_id,)).fetchone()[0])
            state['revision'] += 1
            _revision(state['revision'])
            self._db.execute('UPDATE meals SET state=? WHERE id=?', (_wire(state), meal_id))

            self._hook('before_commit')
            commit_attempted = True
            self._db.execute('COMMIT')
            committed = True
            self._hook('after_commit')
            return SessionGrant(organizer_id, credential)
        except AuthorityError:
            self._rollback()
            if committed:
                raise AuthorityError('commit_uncertain') from None
            raise
        except sqlite3.Error as error:
            try:
                transaction_open = self._db is not None and self._db.in_transaction
            except Exception:
                transaction_open = None
            uncertain = committed or (commit_attempted and transaction_open is not True)
            if uncertain:
                self._rollback()
                raise AuthorityError('commit_uncertain') from None
            self._storage_failure(error)
        except Exception:
            self._rollback()
            raise AuthorityError('commit_uncertain' if committed else 'storage_error') from None

    def _finalized_allocation(self, credential, meal_id, participant_id, *, initiate=False):
        """Authorized accepted-Finalize seam. Caller owns a short SQLite transaction.

        Never derives identity from the mutable snapshot revision or recalculates money.
        The simulation helper uses this connection so authorization and intent commit
        share one consistent authority snapshot.
        """
        _id(meal_id)
        _id(participant_id)
        actor, organizer = self._authenticate(_verifier(credential), meal_id)
        _require(bool(organizer) if initiate else bool(organizer) or actor == participant_id, 'forbidden')
        target = self._db.execute('SELECT active FROM participants WHERE meal_id=? AND id=?',
                                  (meal_id, participant_id)).fetchone()
        _require(target is not None, 'participant_not_found')
        _require(target[0] == 1, 'participant_inactive')
        state = json.loads(self._db.execute('SELECT state FROM meals WHERE id=?', (meal_id,)).fetchone()[0])
        _require(state['calculation'] is not None, 'meal_not_finalized')
        finalizations = []
        for final_actor, command_id, body, digest, result in self._db.execute(
                'SELECT participant_id,command_id,body,digest,result FROM commands WHERE meal_id=? AND security=0', (meal_id,)):
            command = json.loads(body)
            accepted = json.loads(result)
            if command.get('kind') == 'Finalize' or accepted.get('kind') == 'Finalize':
                _require(command.get('kind') == accepted.get('kind') == 'Finalize', 'invalid_finalization_basis')
                _require(_wire(command) == body and _wire(accepted) == result
                         and digest == hashlib.sha256(b'settletable-command-digest-v1\0' + body).digest(),
                         'invalid_finalization_basis')
                _id(final_actor)
                _id(command_id)
                _require(command.get('command_id') == accepted.get('command_id') == command_id,
                         'invalid_finalization_basis')
                revision, financial_revision = accepted.get('revision'), accepted.get('financial_revision')
                _require(type(revision) is int and 1 <= revision <= state['revision']
                         and type(financial_revision) is int and financial_revision == state['financial_revision']
                         and command.get('expected_revision') == revision - 1
                         and command.get('expected_financial_revision') == financial_revision
                         and accepted.get('calculation') == state['calculation'], 'invalid_finalization_basis')
                finalizations.append((final_actor, command_id, accepted, result))
        _require(len(finalizations) == 1, 'invalid_finalization_basis')
        final_actor, command_id, accepted, result = finalizations[0]
        rows = accepted['calculation'].get('consumption')
        _require(type(rows) is list and 1 <= len(rows) <= 100, 'invalid_finalization_basis')
        seen, amount = set(), None
        for row in rows:
            _require(type(row) is dict and set(row) == {'participant_id', 'sen'}, 'invalid_finalization_basis')
            _id(row['participant_id'])
            _require(row['participant_id'] not in seen and type(row['sen']) is int
                     and 0 <= row['sen'] <= 1_000_000_000, 'invalid_finalization_basis')
            seen.add(row['participant_id'])
            if row['participant_id'] == participant_id:
                amount = row['sen']
        _require(amount is not None, 'invalid_finalization_basis')
        return {'meal_id': meal_id, 'finalize_actor_id': final_actor, 'finalize_command_id': command_id,
                'participant_id': participant_id, 'revision': accepted['revision'],
                'financial_revision': accepted['financial_revision'],
                'result_digest': hashlib.sha256(result).hexdigest(), 'amountCents': amount, 'currency': 'MYR'}

    def finalized_allocation(self, credential, meal_id, participant_id):
        """Read the authorized immutable basis without changing accepted command bytes."""
        try:
            self._db.execute('BEGIN')
            basis = self._finalized_allocation(credential, meal_id, participant_id)
            self._db.execute('COMMIT')
            return basis
        except AuthorityError:
            self._rollback()
            raise
        except sqlite3.Error as error:
            self._storage_failure(error)
        except Exception:
            self._rollback()
            raise AuthorityError('invalid_finalization_basis') from None

    def payment_simulation(self, credential, meal_id, participant_id, config, *, create=False):
        from .payment_simulation import simulation_intent
        return simulation_intent(self, credential, meal_id, participant_id, config, create=create)

    def observe_payment_simulation(self, credential, meal_id, participant_id, config, observation):
        from .payment_simulation import store_observation
        return store_observation(self, credential, meal_id, participant_id, config, observation)

    def authenticate(self, credential, meal_id):
        verifier = _verifier(credential)
        _id(meal_id)
        try:
            _require(self._db is not None, 'storage_error')
            self._db.execute('BEGIN')
            row = self._authenticate(verifier, meal_id)
            self._db.execute('COMMIT')
            return row[0], bool(row[1])
        except AuthorityError:
            self._rollback()
            raise
        except Exception:
            self._rollback()
            raise AuthorityError('storage_error') from None

    def redeem_invitation(self, invitation_token, meal_id, *, session_ttl=3600):
        inv_verifier = _invitation_verifier(invitation_token)
        _id(meal_id)
        _require(type(session_ttl) is int and 1 <= session_ttl <= 2592000)
        committed = False
        commit_attempted = False
        try:
            credential = secrets.token_urlsafe(32)
            sess_verifier = _verifier(credential)
            _require(self._db is not None, 'storage_error')
            self._db.execute('BEGIN IMMEDIATE')
            now = self._now()
            row = self._db.execute('''SELECT participant_id,expires,consumed,revoked
                FROM invitations WHERE verifier=? AND meal_id=?''',
                (inv_verifier, meal_id)).fetchone()
            _require(row is not None and row[1] > now and row[2] == 0 and row[3] == 0, 'invalid_invitation')
            participant_id = row[0]
            target = self._db.execute('SELECT organizer,active FROM participants WHERE meal_id=? AND id=?',
                                      (meal_id, participant_id)).fetchone()
            _require(target is not None and not target[0] and target[1] == 1, 'invalid_invitation')
            gen_row = self._db.execute('SELECT generation FROM participant_lifecycle WHERE meal_id=? AND participant_id=?',
                                       (meal_id, participant_id)).fetchone()
            current_gen = 1 if gen_row is None else gen_row[0]
            _require(current_gen < 64, 'resource_limit')
            next_gen = current_gen + 1
            self._db.execute('''INSERT INTO participant_lifecycle (meal_id,participant_id,generation)
                VALUES (?,?,?) ON CONFLICT(meal_id,participant_id) DO UPDATE SET generation=?''',
                (meal_id, participant_id, next_gen, next_gen))
            self._db.execute('UPDATE invitations SET consumed=1 WHERE verifier=?', (inv_verifier,))
            sess_expires = now + session_ttl
            self._db.execute('''INSERT INTO sessions (verifier,meal_id,participant_id,expires,revoked)
                VALUES (?,?,?,?,0)
                ON CONFLICT(meal_id,participant_id) DO UPDATE SET verifier=?,expires=?,revoked=0''',
                (sess_verifier, meal_id, participant_id, sess_expires, sess_verifier, sess_expires))
            # SPEC I6: re-keying a seat evicts any account bound to it; the rightful
            # holder re-binds with the fresh guest session.
            self._revoke_account_membership(meal_id, participant_id, 'seat_rekeyed')
            self._forget_seat_holder(meal_id, participant_id)
            state = json.loads(self._db.execute('SELECT state FROM meals WHERE id=?', (meal_id,)).fetchone()[0])
            state['revision'] += 1
            _revision(state['revision'])
            self._db.execute('UPDATE meals SET state=? WHERE id=?', (_wire(state), meal_id))
            self._hook('before_commit')
            commit_attempted = True
            self._db.execute('COMMIT')
            committed = True
            self._hook('after_commit')
            return SessionGrant(participant_id, credential)
        except AuthorityError:
            self._rollback()
            if committed:
                raise AuthorityError('commit_uncertain') from None
            raise
        except sqlite3.Error as error:
            try:
                transaction_open = self._db is not None and self._db.in_transaction
            except Exception:
                transaction_open = None
            uncertain = committed or (commit_attempted and transaction_open is not True)
            if uncertain:
                self._rollback()
                raise AuthorityError('commit_uncertain') from None
            self._storage_failure(error)
        except Exception:
            self._rollback()
            raise AuthorityError('commit_uncertain' if committed else 'storage_error') from None

    def rotate_session(self, credential, meal_id, *, session_ttl=3600):
        # SPEC I7: rotation re-keys a guest meal session; an account session never
        # converts into a fresh guest credential.
        _require(type(credential) is str, 'invalid_session')
        verifier = _verifier(credential)
        _id(meal_id)
        _require(type(session_ttl) is int and 1 <= session_ttl <= 2592000)
        committed = False
        commit_attempted = False
        try:
            new_credential = secrets.token_urlsafe(32)
            new_verifier = _verifier(new_credential)
            _require(self._db is not None, 'storage_error')
            self._db.execute('BEGIN IMMEDIATE')
            actor, organizer = self._authenticate(verifier, meal_id)
            _require(not organizer, 'forbidden')
            gen_row = self._db.execute('SELECT generation FROM participant_lifecycle WHERE meal_id=? AND participant_id=?',
                                       (meal_id, actor)).fetchone()
            current_gen = 1 if gen_row is None else gen_row[0]
            _require(current_gen < 64, 'resource_limit')
            next_gen = current_gen + 1
            self._db.execute('''INSERT INTO participant_lifecycle (meal_id,participant_id,generation)
                VALUES (?,?,?) ON CONFLICT(meal_id,participant_id) DO UPDATE SET generation=?''',
                (meal_id, actor, next_gen, next_gen))
            now = self._now()
            sess_expires = now + session_ttl
            self._db.execute('UPDATE sessions SET verifier=?,expires=?,revoked=0 WHERE meal_id=? AND participant_id=?',
                             (new_verifier, sess_expires, meal_id, actor))
            self._hook('before_commit')
            commit_attempted = True
            self._db.execute('COMMIT')
            committed = True
            self._hook('after_commit')
            return SessionGrant(actor, new_credential)
        except AuthorityError:
            self._rollback()
            if committed:
                raise AuthorityError('commit_uncertain') from None
            raise
        except sqlite3.Error as error:
            try:
                transaction_open = self._db is not None and self._db.in_transaction
            except Exception:
                transaction_open = None
            uncertain = committed or (commit_attempted and transaction_open is not True)
            if uncertain:
                self._rollback()
                raise AuthorityError('commit_uncertain') from None
            self._storage_failure(error)
        except Exception:
            self._rollback()
            raise AuthorityError('commit_uncertain' if committed else 'storage_error') from None

    def create_join_request(self, meal_id, display_name, *, ttl=900):
        _id(meal_id)
        _text(display_name, 64)
        _require(type(ttl) is int and 60 <= ttl <= 86400, 'invalid_input')
        cleaned = display_name.strip()
        _require(len(cleaned) > 0, 'invalid_input')
        try:
            _require(self._db is not None, 'storage_error')
            self._db.execute('BEGIN IMMEDIATE')
            meal_row = self._db.execute('SELECT 1 FROM meals WHERE id=?', (meal_id,)).fetchone()
            _require(meal_row is not None, 'meal_not_found')

            now = self._now()
            # Bounded resource defense against table flooding
            active_count = self._db.execute('''SELECT COUNT(*) FROM join_requests
                WHERE meal_id=? AND status='pending' AND expires>?''', (meal_id, now)).fetchone()[0]
            _require(active_count < 20, 'resource_limit')
            total_count = self._db.execute('SELECT COUNT(*) FROM join_requests WHERE meal_id=?', (meal_id,)).fetchone()[0]
            _require(total_count < 100, 'resource_limit')

            # Anti-enumeration defense: all invalid targets (non-existent, organizer, inactive, ambiguous)
            # return the exact same generic AuthorityError('invalid_join_target') to prevent enumeration.
            parts = self._db.execute('SELECT id, name, organizer, active FROM participants WHERE meal_id=?', (meal_id,)).fetchall()
            matching = [p for p in parts if p[1].strip().lower() == cleaned.lower()]
            _require(len(matching) == 1, 'invalid_join_target')
            target_id, target_name, is_organizer, is_active = matching[0]
            _require(not is_organizer and is_active == 1, 'invalid_join_target')

            # DoS defense: An attacker cannot repeatedly submit requests to invalidate pending requests.
            # If an active pending request already exists for this participant, reject duplicate creation.
            existing_pending = self._db.execute('''SELECT 1 FROM join_requests
                WHERE meal_id=? AND participant_id=? AND status='pending' AND expires>?''',
                (meal_id, target_id, now)).fetchone()
            _require(existing_pending is None, 'active_join_request_exists')

            token = secrets.token_urlsafe(32)
            verifier = _join_claim_verifier(token)
            req_id = f'req-{secrets.token_urlsafe(16)}'
            expires = now + ttl
            self._db.execute('''INSERT INTO join_requests (id, meal_id, participant_id, display_name, verifier, status, created_at, expires)
                VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)''',
                (req_id, meal_id, target_id, target_name, verifier, now, expires))
            # Note: We deliberately DO NOT increment state['revision'] on unauthenticated join requests.
            # Unauthenticated submissions do not alter meal state, draft receipt, or claims.
            # Bumping meal revision on unauthenticated requests would allow external callers to cause
            # revision_conflict on active diners and the organizer.
            self._db.execute('COMMIT')
            return req_id, token, target_id, target_name
        except AuthorityError:
            self._rollback()
            raise
        except sqlite3.Error as error:
            self._storage_failure(error)
        except Exception:
            self._rollback()
            raise AuthorityError('storage_error') from None

    def list_join_requests(self, organizer_credential, meal_id):
        verifier = _verifier(organizer_credential)
        _id(meal_id)
        try:
            _require(self._db is not None, 'storage_error')
            self._db.execute('BEGIN')
            row = self._authenticate(verifier, meal_id)
            _require(bool(row[1]), 'forbidden')
            now = self._now()
            rows = self._db.execute('''SELECT id, participant_id, display_name, status, created_at, expires
                FROM join_requests WHERE meal_id=? AND expires>? AND status IN ('pending', 'approved')
                ORDER BY created_at DESC''', (meal_id, now)).fetchall()
            result = tuple(JoinRequestRecord(r[0], r[1], r[2], r[3], r[4], r[5]) for r in rows)
            self._db.execute('COMMIT')
            return result
        except AuthorityError:
            self._rollback()
            raise
        except sqlite3.Error as error:
            self._storage_failure(error)
        except Exception:
            self._rollback()
            raise AuthorityError('storage_error') from None

    def review_join_request(self, organizer_credential, meal_id, request_id, action):
        verifier = _verifier(organizer_credential)
        _id(meal_id)
        _id(request_id)
        _require(action in ('approve', 'reject'), 'invalid_input')
        try:
            _require(self._db is not None, 'storage_error')
            self._db.execute('BEGIN IMMEDIATE')
            row = self._authenticate(verifier, meal_id)
            _require(bool(row[1]), 'forbidden')
            now = self._now()
            req = self._db.execute('''SELECT participant_id, status, expires
                FROM join_requests WHERE id=? AND meal_id=?''',
                (request_id, meal_id)).fetchone()
            _require(req is not None, 'join_request_not_found')
            part_id, status, expires = req
            _require(expires > now, 'join_request_expired')
            _require(status == 'pending', 'join_request_conflict')

            if action == 'approve':
                target = self._db.execute('SELECT organizer, active FROM participants WHERE meal_id=? AND id=?',
                                          (meal_id, part_id)).fetchone()
                _require(target is not None and not target[0] and target[1] == 1, 'participant_inactive')
                new_status = 'approved'
            else:
                new_status = 'rejected'

            up = self._db.execute('''UPDATE join_requests SET status=? WHERE id=? AND status='pending' ''',
                                  (new_status, request_id)).rowcount
            _require(up == 1, 'join_request_conflict')
            state = json.loads(self._db.execute('SELECT state FROM meals WHERE id=?', (meal_id,)).fetchone()[0])
            state['revision'] += 1
            _revision(state['revision'])
            self._db.execute('UPDATE meals SET state=? WHERE id=?', (_wire(state), meal_id))
            self._db.execute('COMMIT')
            return new_status
        except AuthorityError:
            self._rollback()
            raise
        except sqlite3.Error as error:
            self._storage_failure(error)
        except Exception:
            self._rollback()
            raise AuthorityError('storage_error') from None

    def inspect_join_request(self, meal_id, request_id, claim_token):
        _id(meal_id)
        _id(request_id)
        verifier = _join_claim_verifier(claim_token)
        try:
            _require(self._db is not None, 'storage_error')
            self._db.execute('BEGIN')
            now = self._now()
            row = self._db.execute('''SELECT participant_id, display_name, status, expires
                FROM join_requests WHERE id=? AND meal_id=? AND verifier=?''',
                (request_id, meal_id, verifier)).fetchone()
            _require(row is not None, 'invalid_join_request')
            part_id, name, status, expires = row
            if expires <= now and status == 'pending':
                status = 'expired'
            self._db.execute('COMMIT')
            return {
                'request_id': request_id,
                'participant_id': part_id,
                'display_name': name,
                'status': status
            }
        except AuthorityError:
            self._rollback()
            raise
        except sqlite3.Error as error:
            self._storage_failure(error)
        except Exception:
            self._rollback()
            raise AuthorityError('storage_error') from None

    def cancel_join_request(self, meal_id, request_id, claim_token):
        _id(meal_id)
        _id(request_id)
        verifier = _join_claim_verifier(claim_token)
        try:
            _require(self._db is not None, 'storage_error')
            self._db.execute('BEGIN IMMEDIATE')
            now = self._now()
            row = self._db.execute('''SELECT status, expires
                FROM join_requests WHERE id=? AND meal_id=? AND verifier=?''',
                (request_id, meal_id, verifier)).fetchone()
            _require(row is not None, 'invalid_join_request')
            status, expires = row
            if status == 'pending':
                self._db.execute('''UPDATE join_requests SET status='cancelled' WHERE id=?''', (request_id,))
            self._db.execute('COMMIT')
            return True
        except AuthorityError:
            self._rollback()
            raise
        except sqlite3.Error as error:
            self._storage_failure(error)
        except Exception:
            self._rollback()
            raise AuthorityError('storage_error') from None

    def claim_join_request(self, meal_id, request_id, claim_token, *, session_ttl=3600):
        _id(meal_id)
        _id(request_id)
        _require(type(session_ttl) is int and 1 <= session_ttl <= 2592000)
        verifier = _join_claim_verifier(claim_token)
        committed = False
        commit_attempted = False
        try:
            credential = secrets.token_urlsafe(32)
            sess_verifier = _verifier(credential)
            _require(self._db is not None, 'storage_error')
            self._db.execute('BEGIN IMMEDIATE')
            now = self._now()
            row = self._db.execute('''SELECT participant_id, status, expires
                FROM join_requests WHERE id=? AND meal_id=? AND verifier=?''',
                (request_id, meal_id, verifier)).fetchone()
            _require(row is not None and row[1] == 'approved' and row[2] > now, 'invalid_join_request')
            participant_id = row[0]

            target = self._db.execute('SELECT organizer, active FROM participants WHERE meal_id=? AND id=?',
                                      (meal_id, participant_id)).fetchone()
            _require(target is not None and not target[0] and target[1] == 1, 'invalid_join_request')

            gen_row = self._db.execute('SELECT generation FROM participant_lifecycle WHERE meal_id=? AND participant_id=?',
                                       (meal_id, participant_id)).fetchone()
            current_gen = 1 if gen_row is None else gen_row[0]
            _require(current_gen < 64, 'resource_limit')
            next_gen = current_gen + 1
            self._db.execute('''INSERT INTO participant_lifecycle (meal_id,participant_id,generation)
                VALUES (?,?,?) ON CONFLICT(meal_id,participant_id) DO UPDATE SET generation=?''',
                (meal_id, participant_id, next_gen, next_gen))

            self._db.execute('''UPDATE join_requests SET status='consumed' WHERE id=?''', (request_id,))

            sess_expires = now + session_ttl
            self._db.execute('''INSERT INTO sessions (verifier,meal_id,participant_id,expires,revoked)
                VALUES (?,?,?,?,0)
                ON CONFLICT(meal_id,participant_id) DO UPDATE SET verifier=?,expires=?,revoked=0''',
                (sess_verifier, meal_id, participant_id, sess_expires, sess_verifier, sess_expires))
            # SPEC I6: re-keying a seat evicts any account bound to it; the rightful
            # holder re-binds with the fresh guest session.
            self._revoke_account_membership(meal_id, participant_id, 'seat_rekeyed')
            self._forget_seat_holder(meal_id, participant_id)

            state = json.loads(self._db.execute('SELECT state FROM meals WHERE id=?', (meal_id,)).fetchone()[0])
            state['revision'] += 1
            _revision(state['revision'])
            self._db.execute('UPDATE meals SET state=? WHERE id=?', (_wire(state), meal_id))
            self._hook('before_commit')
            commit_attempted = True
            self._db.execute('COMMIT')
            committed = True
            self._hook('after_commit')
            return SessionGrant(participant_id, credential)
        except AuthorityError:
            self._rollback()
            if committed:
                raise AuthorityError('commit_uncertain') from None
            raise
        except sqlite3.Error as error:
            try:
                transaction_open = self._db is not None and self._db.in_transaction
            except Exception:
                transaction_open = None
            uncertain = committed or (commit_attempted and transaction_open is not True)
            if uncertain:
                self._rollback()
                raise AuthorityError('commit_uncertain') from None
            self._storage_failure(error)
        except Exception:
            self._rollback()
            raise AuthorityError('commit_uncertain' if committed else 'storage_error') from None

    @staticmethod
    def _receipt_issues(state):
        receipt = state['receipt']
        if receipt is None or not receipt['items']:
            return ('missing_receipt',)
        values = [receipt['subtotal_sen'], receipt['total_sen'], receipt['included_tax_sen']]
        values += [i['line_sen'] for i in receipt['items']]
        values += [a['amount_sen'] for a in receipt['adjustments']]
        if None in values:
            return ('missing_amount',)
        subtotal = sum(i['line_sen'] for i in receipt['items'])
        issues = []
        if subtotal != receipt['subtotal_sen']:
            issues.append('subtotal_mismatch')
        if subtotal + sum(a['amount_sen'] for a in receipt['adjustments']) != receipt['total_sen']:
            issues.append('receipt_total_mismatch')
        for change in receipt['adjustments']:
            base = sum(i['line_sen'] for i in receipt['items'] if i['id'] in change['eligible_item_ids'])
            if change['kind'] == 'discount' and -change['amount_sen'] > base:
                issues.append('discount_over_base')
            if change['amount_sen'] and not base:
                issues.append('zero_base')
        return tuple(sorted(set(issues)))

    @classmethod
    def _issues(cls, state):
        issues = list(cls._receipt_issues(state))
        if any(c['financial_revision'] != state['financial_revision'] for c in state['claims']):
            issues.append('pending_claim')
        if state['receipt'] is not None:
            for item in state['receipt']['items']:
                if item['line_sen'] == 0:
                    continue
                quantity = sum((Fraction(*c['quantity']) for c in state['claims']
                                if c['item_id'] == item['id'] and c['financial_revision'] == state['financial_revision']), Fraction())
                if quantity != Fraction(*item['quantity']):
                    issues.append('incomplete_quantity')
        return tuple(sorted(set(issues)))

    def _permission(self, actor, organizer, meal_id, data):
        kind = data['kind']
        if kind == 'SetOwnQuantity':
            pass
        elif kind == 'ReportContribution':
            _require(actor == data['participant_id'], 'not_the_payer')
        elif kind == 'CancelContribution':
            row = self._db.execute('SELECT created_by FROM pending_contributions WHERE meal_id=? AND report_id=?',
                                   (meal_id, data['report_id'])).fetchone()
            _require(row is not None and row[0] == actor, 'forbidden')
        elif kind == 'ReportTransfer':
            _require(actor == data['sender_id'], 'not_the_sender')
        elif kind == 'ConfirmTransfer':
            row = self._db.execute('SELECT receiver_id, sender_id FROM pending_transfers WHERE meal_id=? AND report_id=?',
                                   (meal_id, data['report_id'])).fetchone()
            _require(row is not None and row[0] == actor, 'not_the_recipient')
            _require(row[1] != actor, 'cannot_confirm_own_payment')
        elif kind == 'DeclineTransfer':
            row = self._db.execute('SELECT receiver_id FROM pending_transfers WHERE meal_id=? AND report_id=?',
                                   (meal_id, data['report_id'])).fetchone()
            _require(row is not None and (row[0] == actor or bool(organizer)), 'not_the_recipient')
        elif kind == 'CancelTransfer':
            row = self._db.execute('SELECT sender_id FROM pending_transfers WHERE meal_id=? AND report_id=?',
                                   (meal_id, data['report_id'])).fetchone()
            _require(row is not None and row[0] == actor, 'not_the_sender')
        else:
            _require(bool(organizer), 'forbidden')
        if kind in ('RevokeSession', 'RevokeMembership', 'RevokeInvitation'):
            target = self._db.execute('SELECT organizer FROM participants WHERE meal_id=? AND id=?',
                                      (meal_id, data['participant_id'])).fetchone()
            _require(target is not None and not target[0] and data['participant_id'] != actor, 'forbidden')

    def _replace_receipt(self, state, data, omitted_scope_ids=()):
        old = state['receipt']
        old_adjustments = {} if old is None else {a['id']: a for a in old['adjustments']}
        for adjustment in data['receipt']['adjustments']:
            previous = old_adjustments.get(adjustment['id'])
            if previous and adjustment['id'] in omitted_scope_ids:
                _require(previous['eligible_item_ids'] == adjustment['eligible_item_ids'])
            if previous and previous.get('scope_mode') == 'all_items':
                _require(adjustment.get('scope_mode') in ('all_items', 'fixed_items'))
        olditems = {} if old is None else {i['id']: i for i in old['items']}
        newitems = {i['id']: i for i in data['receipt']['items']}
        oldsources = set() if old is None else {i['id'] for i in old['items'] + old['adjustments']}
        newsources = {i['id'] for i in data['receipt']['items'] + data['receipt']['adjustments']}
        _require(not newsources.intersection(state['retired_ids']), 'retired_source')
        _require(not (set(olditems) & (newsources - set(newitems))), 'source_kind_conflict')
        _require(not ((oldsources - set(olditems)) & set(newitems)), 'source_kind_conflict')
        removed = set(olditems) - set(newitems)
        _require(not any(c['item_id'] in removed for c in state['claims']), 'claimed_item_deletion')
        state['retired_ids'] = sorted(set(state['retired_ids']) | (oldsources - newsources))
        revisions = {}
        for item_id, item in newitems.items():
            previous = state['item_revisions'].get(item_id, 0)
            revisions[item_id] = previous + int(olditems.get(item_id) != item)
            _revision(revisions[item_id])
        state['item_revisions'] = revisions
        state['receipt'] = data['receipt']
        state['financial_revision'] += 1
        _revision(state['financial_revision'])
        state['review'] = None
        return _claims(state)

    def _set_own_quantity(self, state, actor, data):
        item_id = data['item_id']
        _require(item_id in state['item_revisions'], 'unknown_item')
        _require(data['expected_item_revision'] == state['item_revisions'][item_id], 'item_revision_conflict')
        item = next(i for i in state['receipt']['items'] if i['id'] == item_id)
        _require(item['line_sen'] > 0, 'complimentary_item')
        previous = [c for c in state['claims'] if c['item_id'] == item_id and c['participant_id'] == actor]
        quantity = data['quantity']
        if quantity is None:
            _require(bool(previous), 'claim_missing')
            state['claims'].remove(previous[0])
        else:
            current = sum((Fraction(*c['quantity']) for c in state['claims']
                           if c['item_id'] == item_id and c['participant_id'] != actor
                           and c['financial_revision'] == state['financial_revision']), Fraction())
            _require(current + Fraction(*quantity) <= Fraction(*item['quantity']), 'quantity_capacity')
            if previous:
                state['claims'].remove(previous[0])
            state['claims'].append({'item_id': item_id, 'participant_id': actor,
                                    'quantity': quantity, 'financial_revision': state['financial_revision']})
        state['item_revisions'][item_id] += 1
        _revision(state['item_revisions'][item_id])
        return tuple(c for c in _claims(state) if c.item_id == item_id and c.participant_id == actor)

    def _assign_participant_quantity(self, meal_id, state, actor, data):
        target_id = data['participant_id']
        target = self._db.execute('SELECT active FROM participants WHERE meal_id=? AND id=?',
                                  (meal_id, target_id)).fetchone()
        _require(target is not None and target[0] == 1, 'forbidden')
        item_id = data['item_id']
        _require(item_id in state['item_revisions'], 'unknown_item')
        _require(data['expected_item_revision'] == state['item_revisions'][item_id], 'item_revision_conflict')
        item = next(i for i in state['receipt']['items'] if i['id'] == item_id)
        _require(item['line_sen'] > 0, 'complimentary_item')
        previous = [c for c in state['claims'] if c['item_id'] == item_id and c['participant_id'] == target_id]
        quantity = data['quantity']
        if quantity is None:
            _require(bool(previous), 'claim_missing')
            state['claims'].remove(previous[0])
        else:
            current = sum((Fraction(*c['quantity']) for c in state['claims']
                           if c['item_id'] == item_id and c['participant_id'] != target_id
                           and c['financial_revision'] == state['financial_revision']), Fraction())
            _require(current + Fraction(*quantity) <= Fraction(*item['quantity']), 'quantity_capacity')
            if previous:
                state['claims'].remove(previous[0])
            claim_entry = {'item_id': item_id, 'participant_id': target_id,
                           'quantity': quantity, 'financial_revision': state['financial_revision'],
                           'assigned_by': actor}
            state['claims'].append(claim_entry)
        state['item_revisions'][item_id] += 1
        _revision(state['item_revisions'][item_id])
        return tuple(c for c in _claims(state) if c.item_id == item_id and c.participant_id == target_id)

    def _set_item_allocations(self, meal_id, state, actor, data):
        item_id = data['item_id']
        _require(item_id in state['item_revisions'], 'unknown_item')
        _require(data['expected_item_revision'] == state['item_revisions'][item_id], 'item_revision_conflict')
        _require(state['receipt'] is not None, 'unknown_item')
        item = next((i for i in state['receipt']['items'] if i['id'] == item_id), None)
        _require(item is not None, 'unknown_item')
        _require(item['line_sen'] > 0, 'complimentary_item')
        allocations = data['allocations']
        part_ids = [a['participant_id'] for a in allocations]
        _require(len(part_ids) == len(set(part_ids)), 'invalid_input')
        for pid in part_ids:
            target = self._db.execute('SELECT active FROM participants WHERE meal_id=? AND id=?',
                                      (meal_id, pid)).fetchone()
            _require(target is not None and target[0] == 1, 'forbidden')
        requested_total = sum((Fraction(*a['quantity']) for a in allocations), Fraction())
        _require(requested_total <= Fraction(*item['quantity']), 'quantity_capacity')
        previous_claims = {c['participant_id']: c for c in state['claims'] if c['item_id'] == item_id}
        state['claims'] = [c for c in state['claims'] if c['item_id'] != item_id]
        for a in allocations:
            pid = a['participant_id']
            qty = a['quantity']
            prev = previous_claims.get(pid)
            if prev is not None and prev['quantity'] == qty and prev['financial_revision'] == state['financial_revision']:
                assigned_by = prev.get('assigned_by')
            else:
                assigned_by = actor
            state['claims'].append({
                'item_id': item_id,
                'participant_id': pid,
                'quantity': qty,
                'financial_revision': state['financial_revision'],
                'assigned_by': assigned_by,
            })
        state['item_revisions'][item_id] += 1
        _revision(state['item_revisions'][item_id])
        return tuple(c for c in _claims(state) if c.item_id == item_id)

    def _review_receipt(self, state, actor, data):
        _require(data['receipt_digest'] == _receipt_digest(state['receipt']), 'receipt_digest_conflict')
        issues = self._receipt_issues(state)
        _require(not issues, issues[0] if issues else 'receipt_issue')
        state['review'] = {'participant_id': actor, 'financial_revision': state['financial_revision'],
                           'receipt_digest': data['receipt_digest'], 'command_id': data['command_id']}

    def _finalize(self, state, meal_id):
        review = state['review']
        _require(review is not None and review['financial_revision'] == state['financial_revision']
                 and review['receipt_digest'] == _receipt_digest(state['receipt']), 'review_required')
        issues = self._issues(state)
        _require(not issues, issues[0] if issues else 'draft_incomplete')
        receipt = state['receipt']
        people = tuple(p[0] for p in self._db.execute('SELECT id FROM participants WHERE meal_id=? ORDER BY id', (meal_id,)))
        items = tuple(calc.Item(i['id'], i['line_sen'],
                                calc.Split('quantity', tuple(calc.Share(c.participant_id, c.quantity)
                                     for c in _claims(state) if c.item_id == i['id'])),
                                Fraction(*i['quantity'])) for i in receipt['items'])
        adjustments = tuple(calc.Adjustment(a['id'], a['kind'], a['amount_sen'],
                                            tuple(a['eligible_item_ids'])) for a in receipt['adjustments'])
        try:
            result = calc.calculate(calc.Meal(people, items, receipt['subtotal_sen'], receipt['total_sen'],
                                               adjustments, receipt['included_tax_sen']))
        except calc.CalculationError:
            raise AuthorityError('calculation_rejected') from None
        state['calculation'] = _calculation_data(result)
        state['finalized_revision'] = state['revision'] + 1

    def _revoke_account_membership(self, meal_id, participant_id, reason):
        # SPEC I6: an account must not keep a seat the organizer has revoked.
        row = self._db.execute('''SELECT account_id FROM account_meal_memberships
            WHERE meal_id=? AND participant_id=? AND revoked=0''', (meal_id, participant_id)).fetchone()
        if row is None:
            return 0
        self._db.execute('UPDATE account_meal_memberships SET revoked=1 WHERE meal_id=? AND participant_id=?',
                         (meal_id, participant_id))
        self._audit('seat_unlinked', row[0], meal_id=meal_id, participant_id=participant_id, detail=reason)
        return 1

    def _revoke(self, meal_id, data):
        now = self._now()
        if data['kind'] == 'RevokeSession':
            sess_up = self._db.execute('UPDATE sessions SET revoked=1 WHERE meal_id=? AND participant_id=? AND revoked=0',
                                       (meal_id, data['participant_id'])).rowcount
            inv_up = self._db.execute('UPDATE invitations SET revoked=1 WHERE meal_id=? AND participant_id=? AND revoked=0 AND consumed=0 AND expires>?',
                                      (meal_id, data['participant_id'], now)).rowcount
            self._db.execute('''UPDATE join_requests SET status='rejected' WHERE meal_id=? AND participant_id=? AND status IN ('pending', 'approved')''',
                             (meal_id, data['participant_id']))
            mem_up = self._revoke_account_membership(meal_id, data['participant_id'], 'seat_revoked')
            self._forget_seat_holder(meal_id, data['participant_id'])
            _require(sess_up + inv_up + mem_up > 0, 'already_revoked')
        elif data['kind'] == 'RevokeMembership':
            part_up = self._db.execute('UPDATE participants SET active=0 WHERE meal_id=? AND id=? AND active=1',
                                       (meal_id, data['participant_id'])).rowcount
            self._db.execute('UPDATE sessions SET revoked=1 WHERE meal_id=? AND participant_id=? AND revoked=0',
                             (meal_id, data['participant_id']))
            self._db.execute('UPDATE invitations SET revoked=1 WHERE meal_id=? AND participant_id=? AND revoked=0 AND consumed=0 AND expires>?',
                             (meal_id, data['participant_id'], now))
            self._db.execute('''UPDATE join_requests SET status='rejected' WHERE meal_id=? AND participant_id=? AND status IN ('pending', 'approved')''',
                             (meal_id, data['participant_id']))
            self._revoke_account_membership(meal_id, data['participant_id'], 'seat_revoked')
            self._forget_seat_holder(meal_id, data['participant_id'])
            _require(part_up == 1, 'already_revoked')
        elif data['kind'] == 'RevokeInvitation':
            inv_up = self._db.execute('UPDATE invitations SET revoked=1 WHERE meal_id=? AND participant_id=? AND revoked=0 AND consumed=0 AND expires>?',
                                      (meal_id, data['participant_id'], now)).rowcount
            _require(inv_up > 0, 'already_revoked')

    def _require_separate(self, meal_id, data, payment, *, recording):
        """The same money must not be counted twice by accident (.scratch/no-double-count/SPEC.md).

        `payment` is (participant,) for the restaurant bill or (sender, receiver) between diners. Whoever
        counts a payment must say it is a separate one if another is already counted for the same people.
        Recording directly also asks about reports still waiting for an answer.
        """
        if data.get('separate_payment'):
            return
        if len(payment) == 1:
            counted, waiting, who = "payer_contributions WHERE status='active'", 'pending_contributions', 'participant_id=?'
        else:
            counted, waiting, who = "peer_transfers WHERE status='confirmed'", 'pending_transfers', 'sender_id=? AND receiver_id=?'
        sources = [counted] + ([f"{waiting} WHERE status='pending'"] if recording else [])
        for source in sources:
            _require(self._db.execute(f'SELECT 1 FROM {source} AND meal_id=? AND {who}',
                                      (meal_id, *payment)).fetchone() is None, 'possible_double_count')

    def _record_contribution(self, meal_id, state, actor, command_id, data):
        _require(state['calculation'] is not None, 'not_finalized')
        participant_id = data['participant_id']
        amount_sen = data['amount_sen']
        payment_method = data.get('payment_method')
        calc_data = state['calculation']
        consumption_participants = {p['participant_id'] for p in calc_data['consumption']}
        _require(participant_id in consumption_participants, 'invalid_participant')
        row = self._db.execute("SELECT COALESCE(SUM(amount_sen), 0) FROM payer_contributions WHERE meal_id=? AND status='active'",
                               (meal_id,)).fetchone()
        active_sum = row[0] if row else 0
        receipt_total = state['receipt']['total_sen']
        _require(active_sum + amount_sen <= receipt_total, 'overpayment_prohibited')
        self._require_separate(meal_id, data, (participant_id,), recording=True)
        contribution_id = derive_contribution_id(meal_id, command_id)
        now = self._now()
        self._db.execute('''
            INSERT INTO payer_contributions (
                meal_id, contribution_id, command_id, participant_id, amount_sen,
                payment_method, created_at, created_by, status
            ) VALUES (?,?,?,?,?,?,?,?,'active')
        ''', (meal_id, contribution_id, command_id, participant_id, amount_sen, payment_method, now, actor))
        return contribution_id

    def _reverse_contribution(self, meal_id, state, actor, command_id, data):
        _require(state['calculation'] is not None, 'not_finalized')
        contribution_id = data['contribution_id']
        reason = data.get('reason')
        row = self._db.execute('SELECT status, participant_id, amount_sen FROM payer_contributions WHERE meal_id=? AND contribution_id=?',
                               (meal_id, contribution_id)).fetchone()
        _require(row is not None, 'contribution_not_found')
        _require(row[0] == 'active', 'invalid_contribution_status')
        participant_id = row[1]
        amount_sen = row[2]

        active_contrib_row = self._db.execute(
            "SELECT COALESCE(SUM(amount_sen), 0) FROM payer_contributions WHERE meal_id=? AND participant_id=? AND status='active'",
            (meal_id, participant_id)).fetchone()
        current_active = active_contrib_row[0] if active_contrib_row else 0
        new_active = current_active - amount_sen

        transfers_row = self._db.execute(
            "SELECT COALESCE(SUM(amount_sen), 0) FROM peer_transfers WHERE meal_id=? AND receiver_id=? AND status='confirmed'",
            (meal_id, participant_id)).fetchone()
        confirmed_received = transfers_row[0] if transfers_row else 0

        _require(new_active >= confirmed_received, 'active_peer_transfers_exist')

        now = self._now()
        self._db.execute('''
            UPDATE payer_contributions
            SET status='reversed', reversed_at=?, reversed_by=?, reversal_command_id=?, reversal_reason=?
            WHERE meal_id=? AND contribution_id=?
        ''', (now, actor, command_id, reason, meal_id, contribution_id))

    def _record_transfer(self, meal_id, state, actor, command_id, data):
        _require(state['calculation'] is not None, 'not_finalized')
        sender_id = data['sender_id']
        receiver_id = data['receiver_id']
        amount_sen = data['amount_sen']
        note = data.get('note')

        _require(sender_id != receiver_id, 'self_transfer_prohibited')
        people_ids = {p[0] for p in self._db.execute('SELECT id FROM participants WHERE meal_id=?', (meal_id,)).fetchall()}
        _require(sender_id in people_ids and receiver_id in people_ids, 'invalid_participant')
        _require(1 <= amount_sen <= 1_000_000_000, 'invalid_input')

        people = self._db.execute('SELECT id, name, organizer, active FROM participants WHERE meal_id=?', (meal_id,)).fetchall()
        part_names = {p[0]: p[1] for p in people}
        active_set = {p[0] for p in people if p[3]}

        contrib_rows = self._db.execute('''
            SELECT contribution_id, command_id, participant_id, amount_sen, payment_method,
                   created_at, created_by, status, reversed_at, reversed_by,
                   reversal_command_id, reversal_reason
            FROM payer_contributions
            WHERE meal_id=?
            ORDER BY created_at ASC, contribution_id ASC
        ''', (meal_id,)).fetchall()
        contrib_records = tuple(
            PayerContributionRecord(
                contribution_id=r[0], command_id=r[1], participant_id=r[2],
                participant_name=part_names.get(r[2], r[2]), amount_sen=r[3],
                payment_method=r[4], created_at=r[5], created_by=r[6], status=r[7],
                reversed_at=r[8], reversed_by=r[9], reversal_command_id=r[10], reversal_reason=r[11],
            ) for r in contrib_rows
        )
        calc_consumption = [(p['participant_id'], p['sen']) for p in state['calculation']['consumption']]
        receipt_total = state['receipt']['total_sen']
        funding, net_balances = compute_net_balances(
            consumption_records=calc_consumption,
            participant_names=part_names,
            active_participants=active_set,
            active_contributions=contrib_records,
            receipt_total_sen=receipt_total,
        )

        xfer_rows = self._db.execute('''
            SELECT transfer_id, command_id, sender_id, receiver_id, amount_sen,
                   note, created_at, created_by, status, reversed_at, reversed_by,
                   reversal_command_id, reversal_reason
            FROM peer_transfers
            WHERE meal_id=?
            ORDER BY created_at ASC, transfer_id ASC
        ''', (meal_id,)).fetchall()
        transfers = tuple(
            PeerTransferRecord(
                transfer_id=r[0], command_id=r[1], sender_id=r[2], receiver_id=r[3],
                amount_sen=r[4], note=r[5], created_at=r[6], created_by=r[7], status=r[8],
                reversed_at=r[9], reversed_by=r[10], reversal_command_id=r[11], reversal_reason=r[12],
            ) for r in xfer_rows
        )
        settlement = compute_settlement(
            base_net_balances=net_balances,
            transfers=transfers,
            unfunded_sen=funding.unfunded_sen,
        )

        bal_map = {b.participant_id: b.outstanding_net_balance_sen for b in settlement.outstanding_net_balances}
        sender_bal = bal_map.get(sender_id, 0)
        receiver_bal = bal_map.get(receiver_id, 0)

        _require(sender_bal < 0, 'not_a_debtor')
        _require(receiver_bal > 0, 'not_a_creditor')

        sender_debt = -sender_bal
        receiver_credit = receiver_bal
        max_allowed = min(sender_debt, receiver_credit)
        _require(amount_sen <= max_allowed, 'over_settlement_prohibited')
        self._require_separate(meal_id, data, (sender_id, receiver_id), recording=True)

        transfer_id = derive_transfer_id(meal_id, command_id)
        now = self._now()
        self._db.execute('''
            INSERT INTO peer_transfers (
                meal_id, transfer_id, command_id, sender_id, receiver_id, amount_sen,
                note, created_at, created_by, status
            ) VALUES (?,?,?,?,?,?,?,?,?,'confirmed')
        ''', (meal_id, transfer_id, command_id, sender_id, receiver_id, amount_sen, note, now, actor))
        return transfer_id

    def _reverse_transfer(self, meal_id, state, actor, command_id, data):
        _require(state['calculation'] is not None, 'not_finalized')
        transfer_id = data['transfer_id']
        reason = data.get('reason')
        row = self._db.execute('SELECT status FROM peer_transfers WHERE meal_id=? AND transfer_id=?',
                               (meal_id, transfer_id)).fetchone()
        _require(row is not None, 'transfer_not_found')
        _require(row[0] == 'confirmed', 'invalid_transfer_status')
        now = self._now()
        self._db.execute('''
            UPDATE peer_transfers
            SET status='reversed', reversed_at=?, reversed_by=?, reversal_command_id=?, reversal_reason=?
            WHERE meal_id=? AND transfer_id=?
        ''', (now, actor, command_id, reason, meal_id, transfer_id))

    def _report_contribution(self, meal_id, state, actor, command_id, data):
        _require(state['calculation'] is not None, 'not_finalized')
        participant_id = data['participant_id']
        amount_sen = data['amount_sen']
        payment_method = data.get('payment_method')
        calc_data = state['calculation']
        consumption_participants = {p['participant_id'] for p in calc_data['consumption']}
        _require(participant_id in consumption_participants, 'invalid_participant')

        part_row = self._db.execute('SELECT active FROM participants WHERE meal_id=? AND id=?',
                                    (meal_id, participant_id)).fetchone()
        _require(part_row is not None and bool(part_row[0]), 'invalid_participant')

        row = self._db.execute("SELECT COALESCE(SUM(amount_sen), 0) FROM payer_contributions WHERE meal_id=? AND status='active'",
                               (meal_id,)).fetchone()
        active_sum = row[0] if row else 0
        receipt_total = state['receipt']['total_sen']
        unfunded_sen = max(0, receipt_total - active_sum)
        _require(amount_sen <= unfunded_sen, 'amount_exceeds_unfunded')

        p_row = self._db.execute(
            "SELECT COALESCE(SUM(amount_sen), 0) FROM pending_contributions WHERE meal_id=? AND participant_id=? AND status='pending'",
            (meal_id, participant_id)).fetchone()
        pending_sum = p_row[0] if p_row else 0
        _require(pending_sum + amount_sen <= unfunded_sen, 'amount_exceeds_unfunded')

        report_id = derive_pending_contribution_id(meal_id, command_id)
        now = self._now()
        self._db.execute('''
            INSERT INTO pending_contributions (
                meal_id, report_id, command_id, participant_id, amount_sen,
                payment_method, created_at, created_by, status
            ) VALUES (?,?,?,?,?,?,?,?,'pending')
        ''', (meal_id, report_id, command_id, participant_id, amount_sen, payment_method, now, actor))
        return report_id

    def _confirm_contribution(self, meal_id, state, actor, command_id, data):
        _require(state['calculation'] is not None, 'not_finalized')
        report_id = data['report_id']
        row = self._db.execute(
            'SELECT status, participant_id, amount_sen, payment_method FROM pending_contributions WHERE meal_id=? AND report_id=?',
            (meal_id, report_id)).fetchone()
        _require(row is not None, 'report_not_found')
        _require(row[0] == 'pending', 'invalid_report_status')
        participant_id, amount_sen, payment_method = row[1], row[2], row[3]

        c_row = self._db.execute("SELECT COALESCE(SUM(amount_sen), 0) FROM payer_contributions WHERE meal_id=? AND status='active'",
                                (meal_id,)).fetchone()
        active_sum = c_row[0] if c_row else 0
        receipt_total = state['receipt']['total_sen']
        _require(active_sum + amount_sen <= receipt_total, 'overpayment_prohibited')
        self._require_separate(meal_id, data, (participant_id,), recording=False)

        contrib_id = derive_contribution_id(meal_id, command_id)
        now = self._now()
        self._db.execute('''
            INSERT INTO payer_contributions (
                meal_id, contribution_id, command_id, participant_id, amount_sen,
                payment_method, created_at, created_by, status
            ) VALUES (?,?,?,?,?,?,?,?,'active')
        ''', (meal_id, contrib_id, command_id, participant_id, amount_sen, payment_method, now, actor))
        self._db.execute('''
            UPDATE pending_contributions
            SET status='confirmed', resolved_at=?, resolved_by=?, contribution_id=?
            WHERE meal_id=? AND report_id=?
        ''', (now, actor, contrib_id, meal_id, report_id))
        return contrib_id, report_id

    def _decline_contribution(self, meal_id, state, actor, command_id, data):
        _require(state['calculation'] is not None, 'not_finalized')
        report_id = data['report_id']
        reason = data.get('reason')
        row = self._db.execute('SELECT status FROM pending_contributions WHERE meal_id=? AND report_id=?',
                               (meal_id, report_id)).fetchone()
        _require(row is not None, 'report_not_found')
        _require(row[0] == 'pending', 'invalid_report_status')
        now = self._now()
        self._db.execute('''
            UPDATE pending_contributions
            SET status='declined', resolved_at=?, resolved_by=?, rejection_reason=?
            WHERE meal_id=? AND report_id=?
        ''', (now, actor, reason, meal_id, report_id))
        return report_id

    def _cancel_contribution(self, meal_id, state, actor, command_id, data):
        _require(state['calculation'] is not None, 'not_finalized')
        report_id = data['report_id']
        row = self._db.execute('SELECT status, created_by FROM pending_contributions WHERE meal_id=? AND report_id=?',
                               (meal_id, report_id)).fetchone()
        _require(row is not None, 'report_not_found')
        _require(row[0] == 'pending', 'invalid_report_status')
        _require(row[1] == actor, 'forbidden')
        now = self._now()
        self._db.execute('''
            UPDATE pending_contributions
            SET status='cancelled', resolved_at=?, resolved_by=?
            WHERE meal_id=? AND report_id=?
        ''', (now, actor, meal_id, report_id))
        return report_id

    def _report_transfer(self, meal_id, state, actor, command_id, data):
        _require(state['calculation'] is not None, 'not_finalized')
        sender_id = data['sender_id']
        receiver_id = data['receiver_id']
        amount_sen = data['amount_sen']
        note = data.get('note')

        _require(sender_id != receiver_id, 'self_transfer_prohibited')
        people = self._db.execute('SELECT id, name, organizer, active FROM participants WHERE meal_id=?', (meal_id,)).fetchall()
        part_names = {p[0]: p[1] for p in people}
        active_set = {p[0] for p in people if p[3]}
        _require(sender_id in active_set and receiver_id in active_set, 'invalid_participant')
        _require(1 <= amount_sen <= 1_000_000_000, 'invalid_input')

        contrib_rows = self._db.execute('''
            SELECT contribution_id, command_id, participant_id, amount_sen, payment_method,
                   created_at, created_by, status, reversed_at, reversed_by,
                   reversal_command_id, reversal_reason
            FROM payer_contributions
            WHERE meal_id=?
            ORDER BY created_at ASC, contribution_id ASC
        ''', (meal_id,)).fetchall()
        contrib_records = tuple(
            PayerContributionRecord(
                contribution_id=r[0], command_id=r[1], participant_id=r[2],
                participant_name=part_names.get(r[2], r[2]), amount_sen=r[3],
                payment_method=r[4], created_at=r[5], created_by=r[6], status=r[7],
                reversed_at=r[8], reversed_by=r[9], reversal_command_id=r[10], reversal_reason=r[11],
            ) for r in contrib_rows
        )
        calc_consumption = [(p['participant_id'], p['sen']) for p in state['calculation']['consumption']]
        receipt_total = state['receipt']['total_sen']
        funding, net_balances = compute_net_balances(
            consumption_records=calc_consumption,
            participant_names=part_names,
            active_participants=active_set,
            active_contributions=contrib_records,
            receipt_total_sen=receipt_total,
        )

        xfer_rows = self._db.execute('''
            SELECT transfer_id, command_id, sender_id, receiver_id, amount_sen,
                   note, created_at, created_by, status, reversed_at, reversed_by,
                   reversal_command_id, reversal_reason
            FROM peer_transfers
            WHERE meal_id=?
            ORDER BY created_at ASC, transfer_id ASC
        ''', (meal_id,)).fetchall()
        transfers = tuple(
            PeerTransferRecord(
                transfer_id=r[0], command_id=r[1], sender_id=r[2], receiver_id=r[3],
                amount_sen=r[4], note=r[5], created_at=r[6], created_by=r[7], status=r[8],
                reversed_at=r[9], reversed_by=r[10], reversal_command_id=r[11], reversal_reason=r[12],
            ) for r in xfer_rows
        )
        settlement = compute_settlement(
            base_net_balances=net_balances,
            transfers=transfers,
            unfunded_sen=funding.unfunded_sen,
        )

        bal_map = {b.participant_id: b.outstanding_net_balance_sen for b in settlement.outstanding_net_balances}
        sender_bal = bal_map.get(sender_id, 0)
        receiver_bal = bal_map.get(receiver_id, 0)

        _require(sender_bal < 0, 'not_a_debtor')
        _require(receiver_bal > 0, 'not_a_creditor')

        sender_debt = -sender_bal
        receiver_credit = receiver_bal
        max_allowed = min(sender_debt, receiver_credit)
        _require(amount_sen <= max_allowed, 'over_settlement_prohibited')

        p_sent = self._db.execute(
            "SELECT COALESCE(SUM(amount_sen), 0) FROM pending_transfers WHERE meal_id=? AND sender_id=? AND status='pending'",
            (meal_id, sender_id)).fetchone()[0]
        _require(p_sent + amount_sen <= sender_debt, 'amount_exceeds_debt')

        p_rcvd = self._db.execute(
            "SELECT COALESCE(SUM(amount_sen), 0) FROM pending_transfers WHERE meal_id=? AND receiver_id=? AND status='pending'",
            (meal_id, receiver_id)).fetchone()[0]
        _require(p_rcvd + amount_sen <= receiver_credit, 'amount_exceeds_credit')

        report_id = derive_pending_transfer_id(meal_id, command_id)
        now = self._now()
        self._db.execute('''
            INSERT INTO pending_transfers (
                meal_id, report_id, command_id, sender_id, receiver_id, amount_sen,
                note, created_at, created_by, status
            ) VALUES (?,?,?,?,?,?,?,?,?,'pending')
        ''', (meal_id, report_id, command_id, sender_id, receiver_id, amount_sen, note, now, actor))
        return report_id

    def _confirm_transfer(self, meal_id, state, actor, command_id, data):
        _require(state['calculation'] is not None, 'not_finalized')
        report_id = data['report_id']
        row = self._db.execute(
            'SELECT status, sender_id, receiver_id, amount_sen, note FROM pending_transfers WHERE meal_id=? AND report_id=?',
            (meal_id, report_id)).fetchone()
        _require(row is not None, 'report_not_found')
        _require(row[0] == 'pending', 'invalid_report_status')
        sender_id, receiver_id, amount_sen, note = row[1], row[2], row[3], row[4]
        _require(receiver_id == actor, 'not_the_recipient')
        _require(sender_id != actor, 'cannot_confirm_own_payment')

        people = self._db.execute('SELECT id, name, organizer, active FROM participants WHERE meal_id=?', (meal_id,)).fetchall()
        part_names = {p[0]: p[1] for p in people}
        active_set = {p[0] for p in people if p[3]}

        contrib_rows = self._db.execute('''
            SELECT contribution_id, command_id, participant_id, amount_sen, payment_method,
                   created_at, created_by, status, reversed_at, reversed_by,
                   reversal_command_id, reversal_reason
            FROM payer_contributions
            WHERE meal_id=?
            ORDER BY created_at ASC, contribution_id ASC
        ''', (meal_id,)).fetchall()
        contrib_records = tuple(
            PayerContributionRecord(
                contribution_id=r[0], command_id=r[1], participant_id=r[2],
                participant_name=part_names.get(r[2], r[2]), amount_sen=r[3],
                payment_method=r[4], created_at=r[5], created_by=r[6], status=r[7],
                reversed_at=r[8], reversed_by=r[9], reversal_command_id=r[10], reversal_reason=r[11],
            ) for r in contrib_rows
        )
        calc_consumption = [(p['participant_id'], p['sen']) for p in state['calculation']['consumption']]
        receipt_total = state['receipt']['total_sen']
        funding, net_balances = compute_net_balances(
            consumption_records=calc_consumption,
            participant_names=part_names,
            active_participants=active_set,
            active_contributions=contrib_records,
            receipt_total_sen=receipt_total,
        )

        xfer_rows = self._db.execute('''
            SELECT transfer_id, command_id, sender_id, receiver_id, amount_sen,
                   note, created_at, created_by, status, reversed_at, reversed_by,
                   reversal_command_id, reversal_reason
            FROM peer_transfers
            WHERE meal_id=?
            ORDER BY created_at ASC, transfer_id ASC
        ''', (meal_id,)).fetchall()
        transfers = tuple(
            PeerTransferRecord(
                transfer_id=r[0], command_id=r[1], sender_id=r[2], receiver_id=r[3],
                amount_sen=r[4], note=r[5], created_at=r[6], created_by=r[7], status=r[8],
                reversed_at=r[9], reversed_by=r[10], reversal_command_id=r[11], reversal_reason=r[12],
            ) for r in xfer_rows
        )
        settlement = compute_settlement(
            base_net_balances=net_balances,
            transfers=transfers,
            unfunded_sen=funding.unfunded_sen,
        )

        bal_map = {b.participant_id: b.outstanding_net_balance_sen for b in settlement.outstanding_net_balances}
        sender_bal = bal_map.get(sender_id, 0)
        receiver_bal = bal_map.get(receiver_id, 0)

        _require(sender_bal < 0, 'not_a_debtor')
        _require(receiver_bal > 0, 'not_a_creditor')

        sender_debt = -sender_bal
        receiver_credit = receiver_bal
        max_allowed = min(sender_debt, receiver_credit)
        _require(amount_sen <= max_allowed, 'over_settlement_prohibited')
        self._require_separate(meal_id, data, (sender_id, receiver_id), recording=False)

        transfer_id = derive_transfer_id(meal_id, command_id)
        now = self._now()
        self._db.execute('''
            INSERT INTO peer_transfers (
                meal_id, transfer_id, command_id, sender_id, receiver_id, amount_sen,
                note, created_at, created_by, status
            ) VALUES (?,?,?,?,?,?,?,?,?,'confirmed')
        ''', (meal_id, transfer_id, command_id, sender_id, receiver_id, amount_sen, note, now, actor))
        self._db.execute('''
            UPDATE pending_transfers
            SET status='confirmed', resolved_at=?, resolved_by=?, transfer_id=?
            WHERE meal_id=? AND report_id=?
        ''', (now, actor, transfer_id, meal_id, report_id))
        return transfer_id, report_id

    def _decline_transfer(self, meal_id, state, actor, command_id, data):
        _require(state['calculation'] is not None, 'not_finalized')
        report_id = data['report_id']
        reason = data.get('reason')
        row = self._db.execute('SELECT status FROM pending_transfers WHERE meal_id=? AND report_id=?',
                               (meal_id, report_id)).fetchone()
        _require(row is not None, 'report_not_found')
        _require(row[0] == 'pending', 'invalid_report_status')
        now = self._now()
        self._db.execute('''
            UPDATE pending_transfers
            SET status='declined', resolved_at=?, resolved_by=?, rejection_reason=?
            WHERE meal_id=? AND report_id=?
        ''', (now, actor, reason, meal_id, report_id))
        return report_id

    def _cancel_transfer(self, meal_id, state, actor, command_id, data):
        _require(state['calculation'] is not None, 'not_finalized')
        report_id = data['report_id']
        row = self._db.execute('SELECT status, sender_id FROM pending_transfers WHERE meal_id=? AND report_id=?',
                               (meal_id, report_id)).fetchone()
        _require(row is not None, 'report_not_found')
        _require(row[0] == 'pending', 'invalid_report_status')
        _require(row[1] == actor, 'not_the_sender')
        now = self._now()
        self._db.execute('''
            UPDATE pending_transfers
            SET status='cancelled', resolved_at=?, resolved_by=?
            WHERE meal_id=? AND report_id=?
        ''', (now, actor, meal_id, report_id))
        return report_id

    def apply(self, credential, meal_id, command, *, replay_only=False, omitted_scope_ids=()):
        verifier = _verifier(credential)
        _id(meal_id)
        data = _command_data(command)
        body = _wire(data)
        digest = hashlib.sha256(b'settletable-command-digest-v1\0' + body).digest()
        committed = False
        commit_attempted = False
        try:
            _require(self._db is not None, 'storage_error')
            self._db.execute('BEGIN IMMEDIATE')
            actor, organizer = self._authenticate(verifier, meal_id)
            self._permission(actor, organizer, meal_id, data)
            saved = self._db.execute('SELECT body,digest,result FROM commands WHERE meal_id=? AND participant_id=? AND command_id=?',
                                     (meal_id, actor, command.command_id)).fetchone()
            if saved is not None:
                _require(saved[0] == body and saved[1] == digest, 'command_conflict')
                result = _decode_result(saved[2])
                self._db.execute('COMMIT')
                return result
            _require(not replay_only)
            state = json.loads(self._db.execute('SELECT state FROM meals WHERE id=?', (meal_id,)).fetchone()[0])
            security = data['kind'] in ('RevokeSession', 'RevokeMembership', 'RevokeInvitation')
            post_finalization = data['kind'] in (
                'RecordContribution', 'ReverseContribution', 'RecordTransfer', 'ReverseTransfer',
                'ReportContribution', 'ConfirmContribution', 'DeclineContribution', 'CancelContribution',
                'ReportTransfer', 'ConfirmTransfer', 'DeclineTransfer', 'CancelTransfer'
            )
            if security:
                _require(self._db.execute('SELECT COUNT(*) FROM commands WHERE meal_id=? AND security=1', (meal_id,)).fetchone()[0] < 15_000,
                         'resource_limit')
            else:
                _require(self._db.execute('SELECT COUNT(*) FROM commands WHERE meal_id=? AND security=0', (meal_id,)).fetchone()[0] < 10_000,
                         'resource_limit')
            if post_finalization:
                _require(state['calculation'] is not None, 'not_finalized')
                if state.get('finalized_revision') is None:
                    state['finalized_revision'] = state['revision']
            elif not security:
                _require(state['calculation'] is None, 'finalized')
            if 'expected_revision' in data:
                _require(data['expected_revision'] == state['revision'], 'revision_conflict')
            if 'expected_financial_revision' in data:
                _require(data['expected_financial_revision'] == state['financial_revision'], 'financial_revision_conflict')
            contrib_id = None
            transfer_id = None
            report_id = None
            if data['kind'] == 'ReplaceReceipt':
                changed = self._replace_receipt(state, data, omitted_scope_ids)
            elif data['kind'] == 'SetOwnQuantity':
                changed = self._set_own_quantity(state, actor, data)
            elif data['kind'] == 'AssignParticipantQuantity':
                changed = self._assign_participant_quantity(meal_id, state, actor, data)
            elif data['kind'] == 'SetItemAllocations':
                changed = self._set_item_allocations(meal_id, state, actor, data)
            elif data['kind'] == 'ReviewReceipt':
                self._review_receipt(state, actor, data)
                changed = ()
            elif data['kind'] == 'Finalize':
                self._finalize(state, meal_id)
                changed = ()
            elif data['kind'] == 'RecordContribution':
                contrib_id = self._record_contribution(meal_id, state, actor, command.command_id, data)
                changed = ()
            elif data['kind'] == 'ReverseContribution':
                self._reverse_contribution(meal_id, state, actor, command.command_id, data)
                changed = ()
            elif data['kind'] == 'RecordTransfer':
                transfer_id = self._record_transfer(meal_id, state, actor, command.command_id, data)
                changed = ()
            elif data['kind'] == 'ReverseTransfer':
                self._reverse_transfer(meal_id, state, actor, command.command_id, data)
                changed = ()
            elif data['kind'] == 'ReportContribution':
                report_id = self._report_contribution(meal_id, state, actor, command.command_id, data)
                changed = ()
            elif data['kind'] == 'ConfirmContribution':
                contrib_id, report_id = self._confirm_contribution(meal_id, state, actor, command.command_id, data)
                changed = ()
            elif data['kind'] == 'DeclineContribution':
                report_id = self._decline_contribution(meal_id, state, actor, command.command_id, data)
                changed = ()
            elif data['kind'] == 'CancelContribution':
                report_id = self._cancel_contribution(meal_id, state, actor, command.command_id, data)
                changed = ()
            elif data['kind'] == 'ReportTransfer':
                report_id = self._report_transfer(meal_id, state, actor, command.command_id, data)
                changed = ()
            elif data['kind'] == 'ConfirmTransfer':
                transfer_id, report_id = self._confirm_transfer(meal_id, state, actor, command.command_id, data)
                changed = ()
            elif data['kind'] == 'DeclineTransfer':
                report_id = self._decline_transfer(meal_id, state, actor, command.command_id, data)
                changed = ()
            elif data['kind'] == 'CancelTransfer':
                report_id = self._cancel_transfer(meal_id, state, actor, command.command_id, data)
                changed = ()
            elif security:
                self._revoke(meal_id, data)
                changed = ()
            else:
                raise AuthorityError('unsupported_command')
            state['revision'] += 1
            _revision(state['revision'])
            state_bytes = _wire(state)
            _require(security or len(state_bytes) <= 900_000, 'resource_limit')
            self._db.execute('UPDATE meals SET state=? WHERE id=?', (state_bytes, meal_id))
            self._hook('after_state')
            result_dict = {'command_id': command.command_id, 'kind': data['kind'],
                           'revision': state['revision'], 'financial_revision': state['financial_revision'],
                           'changed_claims': [_claim_data(c) for c in changed],
                           'calculation': state['calculation'] if data['kind'] == 'Finalize' else None}
            if contrib_id is not None:
                result_dict['contribution_id'] = contrib_id
            if transfer_id is not None:
                result_dict['transfer_id'] = transfer_id
            if report_id is not None:
                result_dict['report_id'] = report_id
            result_bytes = _wire(result_dict)
            self._db.execute('INSERT INTO commands VALUES (?,?,?,?,?,?,?)',
                             (meal_id, actor, command.command_id, body, digest, result_bytes, int(security)))
            self._hook('after_result')
            self._hook('before_commit')
            commit_attempted = True
            self._db.execute('COMMIT')
            committed = True
            self._hook('after_commit')
            return _decode_result(result_bytes)
        except AuthorityError:
            self._rollback()
            if committed:
                raise AuthorityError('commit_uncertain') from None
            raise
        except sqlite3.Error as error:
            try:
                transaction_open = self._db is not None and self._db.in_transaction
            except Exception:
                transaction_open = None
            uncertain = committed or (commit_attempted and transaction_open is not True)
            if uncertain:
                self._rollback()
                raise AuthorityError('commit_uncertain') from None
            self._storage_failure(error)
        except Exception:
            self._rollback()
            raise AuthorityError('commit_uncertain' if committed else 'storage_error') from None

    def get_notion_export(self, meal_id, finalized_revision):
        try:
            row = self._db.execute(
                'SELECT page_id, page_url, exported_at, export_digest, status, public_url '
                'FROM notion_exports WHERE meal_id = ? AND finalized_revision = ?',
                (meal_id, finalized_revision),
            ).fetchone()
            if not row:
                return None
            status = row[4]
            digest = row[3]
            if status == 'in_progress' and (self._now() - row[2]) > 75.0:
                status = 'failed'
                digest = 'timeout'
            return {
                'page_id': row[0],
                'page_url': row[1],
                'exported_at': row[2],
                'export_digest': digest,
                'status': status,
                'public_url': row[5],
            }
        except sqlite3.Error as err:
            self._storage_failure(err)

    def set_notion_public_url(self, organizer_credential, meal_id, public_url):
        verifier = _verifier(organizer_credential)
        _id(meal_id)
        if public_url is not None:
            _require(isinstance(public_url, str), 'invalid_input')
            public_url = public_url.strip()
            if public_url:
                _require(len(public_url) <= 512, 'invalid_input')
                import urllib.parse
                parsed = urllib.parse.urlparse(public_url)
                _require(parsed.scheme == 'https', 'invalid_input')
                _require(not parsed.username and not parsed.password, 'invalid_input')
                host = (parsed.hostname or '').lower()
                _require(host in ('notion.site', 'notion.so', 'notion.com') or host.endswith('.notion.site') or host.endswith('.notion.so') or host.endswith('.notion.com'), 'invalid_input')
                _require(not any(sub in public_url for sub in ('/claim-organizer/', '/invite/', '/join/')), 'invalid_input')
                _require('claim-organizer' not in public_url.lower(), 'invalid_input')
            else:
                public_url = None
        try:
            _require(self._db is not None, 'storage_error')
            self._db.execute('BEGIN IMMEDIATE')
            actor, is_organizer = self._authenticate(verifier, meal_id)
            _require(is_organizer, 'forbidden')

            meal_row = self._db.execute('SELECT state FROM meals WHERE id=?', (meal_id,)).fetchone()
            _require(meal_row is not None, 'not_found')
            state = json.loads(meal_row[0])
            _require(state.get('calculation') is not None, 'not_finalized')
            rev = state.get('finalized_revision') or state.get('revision', 0)

            row = self._db.execute('SELECT status FROM notion_exports WHERE meal_id=? AND finalized_revision=?', (meal_id, rev)).fetchone()
            _require(row is not None, 'not_found')

            self._db.execute('UPDATE notion_exports SET public_url=? WHERE meal_id=? AND finalized_revision=?',
                             (public_url, meal_id, rev))
            self._db.execute('COMMIT')
            return public_url
        except AuthorityError:
            self._rollback()
            raise
        except sqlite3.Error as err:
            self._storage_failure(err)

    def record_notion_export_in_progress(self, meal_id, finalized_revision, export_digest):
        try:
            self._db.execute('BEGIN IMMEDIATE')
            now = self._now()
            self._db.execute(
                'INSERT INTO notion_exports (meal_id, finalized_revision, page_id, page_url, exported_at, export_digest, status) '
                'VALUES (?, ?, ?, ?, ?, ?, ?) '
                'ON CONFLICT(meal_id, finalized_revision) DO UPDATE SET '
                'status = excluded.status, exported_at = excluded.exported_at, export_digest = excluded.export_digest '
                'WHERE notion_exports.status != "completed" OR excluded.export_digest != notion_exports.export_digest',
                (meal_id, finalized_revision, '', '', now, export_digest, 'in_progress'),
            )
            self._db.execute('COMMIT')
        except sqlite3.Error as err:
            self._rollback()
            self._storage_failure(err)

    def record_notion_export_failed(self, meal_id, finalized_revision, error_code):
        try:
            self._db.execute('BEGIN IMMEDIATE')
            now = self._now()
            self._db.execute(
                'INSERT INTO notion_exports (meal_id, finalized_revision, page_id, page_url, exported_at, export_digest, status) '
                'VALUES (?, ?, ?, ?, ?, ?, ?) '
                'ON CONFLICT(meal_id, finalized_revision) DO UPDATE SET '
                'status = excluded.status, exported_at = excluded.exported_at, export_digest = excluded.export_digest '
                'WHERE notion_exports.status != "completed"',
                (meal_id, finalized_revision, '', '', now, str(error_code)[:128], 'failed'),
            )
            self._db.execute('COMMIT')
        except sqlite3.Error as err:
            self._rollback()
            self._storage_failure(err)

    def record_notion_export_completed(self, meal_id, finalized_revision, page_id, page_url, export_digest):
        try:
            self._db.execute('BEGIN IMMEDIATE')
            now = self._now()
            self._db.execute(
                'INSERT INTO notion_exports (meal_id, finalized_revision, page_id, page_url, exported_at, export_digest, status) '
                'VALUES (?, ?, ?, ?, ?, ?, ?) '
                'ON CONFLICT(meal_id, finalized_revision) DO UPDATE SET '
                'page_id = excluded.page_id, page_url = excluded.page_url, '
                'exported_at = excluded.exported_at, export_digest = excluded.export_digest, status = excluded.status',
                (meal_id, finalized_revision, page_id, page_url, now, export_digest, 'completed'),
            )
            self._db.execute('COMMIT')
        except sqlite3.Error as err:
            self._rollback()
            self._storage_failure(err)

    def clear_notion_export(self, meal_id, finalized_revision):
        try:
            self._db.execute('BEGIN IMMEDIATE')
            self._db.execute(
                'DELETE FROM notion_exports WHERE meal_id = ? AND finalized_revision = ? AND status = ?',
                (meal_id, finalized_revision, 'in_progress'),
            )
            self._db.execute('COMMIT')
        except sqlite3.Error as err:
            self._rollback()
            self._storage_failure(err)

    def _discard_photo_file(self, filename):
        """Delete a photo file that no row names. Call it with no transaction open.

        The same image always gets the same filename, so another request may have stored it
        again since this one's transaction ended. Stores move their file into place under the
        write lock, so holding that lock keeps the check true until the file is gone. On any
        failure the file stays until the next sweep: an unused file is harmless, a missing
        one is not.
        """
        try:
            _require(self._db is not None, 'storage_error')
            self._db.execute('BEGIN IMMEDIATE')
            if self._db.execute('SELECT 1 FROM receipt_photos WHERE filename=?', (filename,)).fetchone() is None:
                path = (self.storage_dir / filename).resolve()
                if path.is_relative_to(self.storage_dir.resolve()):
                    path.unlink(missing_ok=True)
        except Exception as error:
            # The caller's own outcome is already decided; cleanup must not change it.
            _log_photo_cleanup_failure(error)
        finally:
            self._rollback()

    def sweep_receipt_photos(self):
        """Delete photo files that no row names and old upload leftovers; return the count.

        Catches what ``_discard_photo_file`` could not delete, including after a crash. It
        never raises, and takes the write lock once. Uploads move their file into place
        under that lock, so no file can gain a row between the check and the unlink.

        A photo whose meal is not in this database is kept: the app never deletes meals, so
        such a file means the photo folder belongs to a different database.
        """
        removed = 0
        try:
            _require(self._db is not None, 'storage_error')
            photos, leftovers = [], []
            oldest_kept = time.time() - _PHOTO_TMP_MAX_AGE_SECONDS
            with os.scandir(self.storage_dir) as entries:
                for entry in entries:
                    photo = _PHOTO_NAME.fullmatch(entry.name)
                    if photo is None and _PHOTO_TMP_NAME.fullmatch(entry.name) is None:
                        continue
                    try:
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        if photo is not None:
                            photos.append((entry.name, photo[1]))
                        elif entry.stat(follow_symlinks=False).st_mtime < oldest_kept:
                            leftovers.append(entry.name)
                    except FileNotFoundError:
                        continue  # Its upload just finished.
            if not photos and not leftovers:
                return removed

            self._db.execute('BEGIN IMMEDIATE')
            # Compared without case because Windows filenames ignore it.
            named = {row[0].lower() for row in self._db.execute('SELECT filename FROM receipt_photos')}
            meals = {_photo_file_prefix(row[0]).lower() for row in self._db.execute('SELECT id FROM meals')}
            unused = [name for name, prefix in photos
                      if name.lower() not in named and prefix.lower() in meals]
            for name in unused + leftovers:
                try:
                    (self.storage_dir / name).unlink()
                    removed += 1
                except FileNotFoundError:
                    pass
                except OSError as error:
                    _log_photo_cleanup_failure(error)
        except Exception as error:
            _log_photo_cleanup_failure(error)
        finally:
            self._rollback()
        return removed

    def store_receipt_photo(self, organizer_credential, meal_id, image_bytes, content_type, width, height):
        verifier = _verifier(organizer_credential)
        _id(meal_id)
        _require(type(image_bytes) is bytes and 1 <= len(image_bytes) <= 5_242_880, 'invalid_image')
        _require(content_type in ('image/jpeg', 'image/png', 'image/webp', 'image/jpg'), 'invalid_image')
        _require(type(width) is int and 1 <= width <= 4096, 'invalid_image')
        _require(type(height) is int and 1 <= height <= 4096, 'invalid_image')
        _require(width * height <= 16_777_216, 'invalid_image')

        ext_map = {'image/jpeg': 'jpg', 'image/jpg': 'jpg', 'image/png': 'png', 'image/webp': 'webp'}
        ext = ext_map.get(content_type, 'jpg')
        normalized_mime = 'image/jpeg' if content_type == 'image/jpg' else content_type
        safe_meal_id = _photo_file_prefix(meal_id)
        sha = hashlib.sha256(image_bytes).hexdigest()
        filename = f"{safe_meal_id}_{sha[:16]}.{ext}"
        tmp_filename = f"{safe_meal_id}_{sha[:16]}_{secrets.token_hex(4)}.tmp"
        tmp_path = self.storage_dir / tmp_filename
        dest_path = self.storage_dir / filename

        old_filename = None
        new_file_created = False
        try:
            _require(self._db is not None, 'storage_error')
            tmp_path.write_bytes(image_bytes)

            self._db.execute('BEGIN IMMEDIATE')
            actor, is_organizer = self._authenticate(verifier, meal_id)
            _require(is_organizer, 'forbidden')

            state_row = self._db.execute('SELECT state FROM meals WHERE id=?', (meal_id,)).fetchone()
            _require(state_row is not None, 'meal_not_found')
            state = json.loads(state_row[0])
            _require(state.get('calculation') is None, 'finalized')

            existing_row = self._db.execute('SELECT filename FROM receipt_photos WHERE meal_id=?', (meal_id,)).fetchone()
            if existing_row:
                old_filename = existing_row[0]

            now = self._now()

            # Atomically move staging file into destination BEFORE committing database metadata
            tmp_path.replace(dest_path)
            new_file_created = True

            self._db.execute('''
                INSERT INTO receipt_photos (meal_id, filename, content_type, byte_size, sha256, width, height, uploaded_at, uploaded_by)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(meal_id) DO UPDATE SET
                    filename=excluded.filename,
                    content_type=excluded.content_type,
                    byte_size=excluded.byte_size,
                    sha256=excluded.sha256,
                    width=excluded.width,
                    height=excluded.height,
                    uploaded_at=excluded.uploaded_at,
                    uploaded_by=excluded.uploaded_by
            ''', (meal_id, filename, normalized_mime, len(image_bytes), sha, width, height, now, actor))

            self._db.execute('COMMIT')

            if old_filename and old_filename != filename:
                self._discard_photo_file(old_filename)

            return {
                'meal_id': meal_id,
                'filename': filename,
                'content_type': normalized_mime,
                'byte_size': len(image_bytes),
                'sha256': sha,
                'width': width,
                'height': height,
                'uploaded_at': now,
                'uploaded_by': actor,
            }
        except AuthorityError:
            self._rollback()
            if new_file_created:
                self._discard_photo_file(filename)
            raise
        except sqlite3.Error as error:
            self._rollback()
            if new_file_created:
                self._discard_photo_file(filename)
            self._storage_failure(error)
        except Exception:
            self._rollback()
            if new_file_created:
                self._discard_photo_file(filename)
            raise AuthorityError('storage_error') from None
        finally:
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError as error:
                _log_photo_cleanup_failure(error)

    def get_receipt_photo(self, credential, meal_id):
        verifier = _verifier(credential)
        _id(meal_id)
        try:
            _require(self._db is not None, 'storage_error')
            self._db.execute('BEGIN')
            actor, is_organizer = self._authenticate(verifier, meal_id)

            row = self._db.execute(
                'SELECT filename, content_type, byte_size, sha256, width, height, uploaded_at, uploaded_by, share_with_diners FROM receipt_photos WHERE meal_id=?',
                (meal_id,)
            ).fetchone()
            _require(row is not None, 'photo_not_found')
            filename, content_type, byte_size, sha256, width, height, uploaded_at, uploaded_by, share_with_diners = row

            if not is_organizer:
                # 1. Meal must be finalized
                meal_row = self._db.execute('SELECT state FROM meals WHERE id=?', (meal_id,)).fetchone()
                _require(meal_row is not None, 'not_found')
                state = json.loads(meal_row[0])
                _require(state.get('calculation') is not None, 'forbidden')

                # 2. Actor must be an active participant
                part_row = self._db.execute('SELECT active FROM participants WHERE meal_id=? AND id=?', (meal_id, actor)).fetchone()
                _require(part_row is not None and bool(part_row[0]), 'forbidden')

                # 3. Sharing must be enabled
                _require(bool(share_with_diners), 'forbidden')

            target_path = (self.storage_dir / filename).resolve()
            _require(target_path.is_relative_to(self.storage_dir.resolve()), 'forbidden')
            _require(target_path.is_file(), 'photo_not_found')
            data = target_path.read_bytes()
            _require(len(data) == byte_size and hashlib.sha256(data).hexdigest() == sha256, 'photo_corrupted')
            self._db.execute('COMMIT')
            meta = {
                'meal_id': meal_id,
                'filename': filename,
                'content_type': content_type,
                'byte_size': byte_size,
                'sha256': sha256,
                'width': width,
                'height': height,
                'uploaded_at': uploaded_at,
                'uploaded_by': uploaded_by,
                'shared': bool(share_with_diners),
            }
            return data, meta
        except AuthorityError:
            self._rollback()
            raise
        except sqlite3.Error as error:
            self._storage_failure(error)
        except Exception:
            self._rollback()
            raise AuthorityError('storage_error') from None

    def set_receipt_photo_sharing(self, organizer_credential, meal_id, enabled: bool):
        verifier = _verifier(organizer_credential)
        _id(meal_id)
        _require(isinstance(enabled, bool), 'invalid_input')
        try:
            _require(self._db is not None, 'storage_error')
            self._db.execute('BEGIN IMMEDIATE')
            actor, is_organizer = self._authenticate(verifier, meal_id)
            _require(is_organizer, 'forbidden')

            meal_row = self._db.execute('SELECT state FROM meals WHERE id=?', (meal_id,)).fetchone()
            _require(meal_row is not None, 'not_found')
            state = json.loads(meal_row[0])
            _require(state.get('calculation') is not None, 'not_finalized')

            photo_row = self._db.execute('SELECT filename FROM receipt_photos WHERE meal_id=?', (meal_id,)).fetchone()
            _require(photo_row is not None, 'photo_not_found')

            self._db.execute('UPDATE receipt_photos SET share_with_diners=? WHERE meal_id=?',
                             (1 if enabled else 0, meal_id))
            self._db.execute('COMMIT')
            return bool(enabled)
        except AuthorityError:
            self._rollback()
            raise
        except sqlite3.Error as error:
            self._storage_failure(error)

    def delete_receipt_photo(self, organizer_credential, meal_id):
        verifier = _verifier(organizer_credential)
        _id(meal_id)
        old_filename = None
        try:
            _require(self._db is not None, 'storage_error')
            self._db.execute('BEGIN IMMEDIATE')
            actor, is_organizer = self._authenticate(verifier, meal_id)
            _require(is_organizer, 'forbidden')

            state_row = self._db.execute('SELECT state FROM meals WHERE id=?', (meal_id,)).fetchone()
            _require(state_row is not None, 'meal_not_found')
            state = json.loads(state_row[0])
            _require(state.get('calculation') is None, 'finalized')

            existing_row = self._db.execute('SELECT filename FROM receipt_photos WHERE meal_id=?', (meal_id,)).fetchone()
            if existing_row:
                old_filename = existing_row[0]
                self._db.execute('DELETE FROM receipt_photos WHERE meal_id=?', (meal_id,))

            self._db.execute('COMMIT')

            if old_filename:
                self._discard_photo_file(old_filename)
        except AuthorityError:
            self._rollback()
            raise
        except sqlite3.Error as error:
            self._storage_failure(error)
        except Exception:
            self._rollback()
            raise AuthorityError('storage_error') from None

    # ------------------------------------------------------------------
    # Payment details (.scratch/payment-details/SPEC.md)
    # ------------------------------------------------------------------

    def _finalized_settlement(self, meal_id):
        state = json.loads(self._db.execute('SELECT state FROM meals WHERE id=?', (meal_id,)).fetchone()[0])
        if state['calculation'] is None:
            return None
        people = self._db.execute('SELECT id,name,organizer,active FROM participants WHERE meal_id=? ORDER BY id',
                                  (meal_id,)).fetchall()
        return self._settlement_for(meal_id, state, people)[0]

    def _readable_payment_details(self, meal_id, reader, settlement):
        """SPEC P3: your own row, and those of the people you are currently told to pay."""
        visible = {reader}
        if settlement is not None:
            visible.update(t.receiver_id for t in settlement.suggested_transfers if t.sender_id == reader)
        # Never select qr_image here: this runs on every snapshot poll.
        rows = self._db.execute('''SELECT participant_id, label, account, qr_sha256, updated_at
            FROM payment_details WHERE meal_id=? ORDER BY participant_id''', (meal_id,)).fetchall()
        return tuple(PaymentDetailsRecord(owner, label, account, sha is not None, sha and sha[:16], updated_at)
                     for owner, label, account, sha, updated_at in rows
                     if owner in visible)

    def _delete_payment_details(self, meal_id, participant_id):
        # SPEC P5: also called whenever a seat gets a new session, so the next holder cannot read
        # these and payers are not sent to the last holder's account.
        self._db.execute('DELETE FROM payment_details WHERE meal_id=? AND participant_id=?',
                         (meal_id, participant_id))

    def _forget_seat_holder(self, meal_id, participant_id):
        """Delete what belongs to the person in a seat, not to the seat, when the holder changes."""
        self._delete_payment_details(meal_id, participant_id)
        self._delete_seat_screenshots(meal_id, participant_id)

    def set_payment_details(self, credential, meal_id, participant_id, label, account, qr):
        """Save how to pay the caller. ``qr`` is ``'keep'``, None, or ``(bytes, content_type)``.

        ``participant_id`` is the seat the caller believes it holds. It grants nothing: a mismatch
        is refused, because another tab may have moved this browser to a different seat."""
        verifier = _verifier(credential)
        _id(meal_id)
        _id(participant_id)
        if label is not None:
            _plain_line(label, 80)
        if account is not None:
            _pay_account(account)
        if qr is not None and qr != 'keep':
            _image(qr, PAYMENT_QR_MAX_BYTES)

        def body():
            actor, _ = self._authenticate(verifier, meal_id)
            _require(actor == participant_id, 'seat_changed')
            settlement = self._finalized_settlement(meal_id)
            _require(settlement is not None, 'not_finalized')
            owed = next((b.outstanding_net_balance_sen for b in settlement.outstanding_net_balances
                         if b.participant_id == actor), 0)
            _require(owed > 0, 'not_a_creditor')
            image, kind, sha = None, None, None
            if qr == 'keep':
                image, kind, sha = self._db.execute('''SELECT qr_image, qr_type, qr_sha256 FROM payment_details
                    WHERE meal_id=? AND participant_id=?''', (meal_id, actor)).fetchone() or (None, None, None)
            elif qr is not None:
                image, kind = qr
                sha = hashlib.sha256(image).hexdigest()
            _require(account is not None or image is not None, 'payment_details_empty')
            self._delete_payment_details(meal_id, actor)
            now = self._now()
            self._db.execute('''INSERT INTO payment_details
                (meal_id, participant_id, label, account, updated_at, qr_type, qr_sha256, qr_image)
                VALUES (?,?,?,?,?,?,?,?)''', (meal_id, actor, label, account, now, kind, sha, image))
            return PaymentDetailsRecord(actor, label, account, sha is not None, sha and sha[:16], now)

        return self._run_write(body)

    def delete_payment_details(self, credential, meal_id, participant_id):
        verifier = _verifier(credential)
        _id(meal_id)
        _id(participant_id)

        def body():
            actor, _ = self._authenticate(verifier, meal_id)
            _require(actor == participant_id, 'seat_changed')
            self._delete_payment_details(meal_id, actor)

        return self._run_write(body)

    def get_payment_qr(self, credential, meal_id, participant_id):
        """(image bytes, content type), under the same rule as the snapshot."""
        verifier = _verifier(credential)
        _id(meal_id)
        _id(participant_id)

        def body():
            reader, _ = self._authenticate(verifier, meal_id)
            readable = self._readable_payment_details(meal_id, reader, self._finalized_settlement(meal_id))
            _require(any(d.participant_id == participant_id and d.has_qr for d in readable),
                     'payment_details_not_found')
            return self._db.execute('''SELECT qr_image, qr_type FROM payment_details
                WHERE meal_id=? AND participant_id=?''', (meal_id, participant_id)).fetchone()

        return self._run_read(body)

    # ------------------------------------------------------------------
    # Transfer screenshots (.scratch/transfer-screenshot/SPEC.md)
    # ------------------------------------------------------------------
    # The trigger delete_resolved_transfer_screenshot deletes an image when its report is answered.

    _SCREENSHOT_READER = """FROM transfer_screenshots s
        JOIN pending_transfers p ON p.meal_id=s.meal_id AND p.report_id=s.report_id
        WHERE s.meal_id=? AND p.status='pending' AND ? IN (p.sender_id, p.receiver_id)"""

    def _readable_transfer_screenshots(self, meal_id, reader):
        """SPEC T3: only the two people in the transfer. Never selects the image: this runs on every poll."""
        rows = self._db.execute(f'SELECT s.report_id, s.image_sha256, s.updated_at {self._SCREENSHOT_READER} '
                                'ORDER BY s.report_id', (meal_id, reader)).fetchall()
        return tuple(TransferScreenshotRecord(report_id, sha[:16], updated_at) for report_id, sha, updated_at in rows)

    def _delete_seat_screenshots(self, meal_id, participant_id):
        # SPEC T6: sent by this seat, or meant for it.
        self._db.execute('''DELETE FROM transfer_screenshots WHERE meal_id=? AND report_id IN
            (SELECT report_id FROM pending_transfers WHERE meal_id=? AND ? IN (sender_id, receiver_id))''',
            (meal_id, meal_id, participant_id))

    def _own_report_status(self, meal_id, report_id, sender):
        row = self._db.execute('SELECT status FROM pending_transfers WHERE meal_id=? AND report_id=? AND sender_id=?',
                               (meal_id, report_id, sender)).fetchone()
        _require(row is not None, 'transfer_screenshot_not_found')
        return row[0]

    def set_transfer_screenshot(self, credential, meal_id, report_id, image):
        """Attach ``(bytes, content_type)`` to the caller's own pending report, replacing any earlier image."""
        verifier = _verifier(credential)
        _id(meal_id)
        _id(report_id)
        _image(image, TRANSFER_SCREENSHOT_MAX_BYTES)

        def body():
            actor, _ = self._authenticate(verifier, meal_id)
            _require(self._own_report_status(meal_id, report_id, actor) == 'pending', 'invalid_report_status')
            others = self._db.execute('''SELECT COUNT(*) FROM transfer_screenshots s
                JOIN pending_transfers p ON p.meal_id=s.meal_id AND p.report_id=s.report_id
                WHERE s.meal_id=? AND p.sender_id=? AND s.report_id!=?''', (meal_id, actor, report_id)).fetchone()[0]
            _require(others < TRANSFER_SCREENSHOTS_PER_SENDER, 'resource_limit')
            in_meal = self._db.execute('SELECT COUNT(*) FROM transfer_screenshots WHERE meal_id=? AND report_id!=?',
                                       (meal_id, report_id)).fetchone()[0]
            _require(in_meal < TRANSFER_SCREENSHOTS_PER_MEAL, 'resource_limit')
            data, kind = image
            sha, now = hashlib.sha256(data).hexdigest(), self._now()
            self._db.execute('''INSERT INTO transfer_screenshots
                (meal_id, report_id, updated_at, image_type, image_sha256, image) VALUES (?,?,?,?,?,?)
                ON CONFLICT(meal_id, report_id) DO UPDATE SET updated_at=excluded.updated_at,
                    image_type=excluded.image_type, image_sha256=excluded.image_sha256, image=excluded.image''',
                (meal_id, report_id, now, kind, sha, data))
            return TransferScreenshotRecord(report_id, sha[:16], now)

        return self._run_write(body)

    def delete_transfer_screenshot(self, credential, meal_id, report_id):
        verifier = _verifier(credential)
        _id(meal_id)
        _id(report_id)

        def body():
            actor, _ = self._authenticate(verifier, meal_id)
            self._own_report_status(meal_id, report_id, actor)
            self._db.execute('DELETE FROM transfer_screenshots WHERE meal_id=? AND report_id=?', (meal_id, report_id))

        return self._run_write(body)

    def get_transfer_screenshot(self, credential, meal_id, report_id):
        """(image bytes, content type), under the same rule as the snapshot."""
        verifier = _verifier(credential)
        _id(meal_id)
        _id(report_id)

        def body():
            reader, _ = self._authenticate(verifier, meal_id)
            row = self._db.execute(f'SELECT s.image, s.image_type {self._SCREENSHOT_READER} AND s.report_id=?',
                                   (meal_id, reader, report_id)).fetchone()
            _require(row is not None, 'transfer_screenshot_not_found')
            return row

        return self._run_read(body)

    # ------------------------------------------------------------------
    # Account identity (.scratch/account-identity/SPEC.md)
    # ------------------------------------------------------------------

    def _run_read(self, body):
        try:
            _require(self._db is not None, 'storage_error')
            self._db.execute('BEGIN')
            result = body()
            self._db.execute('COMMIT')
            return result
        except AuthorityError:
            self._rollback()
            raise
        except sqlite3.Error as error:
            self._storage_failure(error)
        except Exception:
            self._rollback()
            raise AuthorityError('storage_error') from None

    def _run_write(self, body):
        committed = False
        commit_attempted = False
        try:
            _require(self._db is not None, 'storage_error')
            self._db.execute('BEGIN IMMEDIATE')
            result = body()
            self._hook('before_commit')
            commit_attempted = True
            self._db.execute('COMMIT')
            committed = True
            self._hook('after_commit')
            return result
        except AuthorityError:
            self._rollback()
            if committed:
                raise AuthorityError('commit_uncertain') from None
            raise
        except sqlite3.Error as error:
            try:
                transaction_open = self._db is not None and self._db.in_transaction
            except Exception:
                transaction_open = None
            if committed or (commit_attempted and transaction_open is not True):
                self._rollback()
                raise AuthorityError('commit_uncertain') from None
            self._storage_failure(error)
        except Exception:
            self._rollback()
            raise AuthorityError('commit_uncertain' if committed else 'storage_error') from None

    def _hash_password(self, password):
        return _identity_call(self._password_hasher.hash, password)

    def _account_for_session(self, verifier):
        row = self._db.execute('''SELECT s.account_id FROM account_sessions s
            JOIN accounts a ON a.id=s.account_id
            WHERE s.verifier=? AND s.revoked=0 AND s.expires_at>? AND a.status='active' ''',
            (verifier.digest, self._now())).fetchone()
        _require(row is not None, 'invalid_session')
        return row[0]

    def _audit(self, event, account_id=None, *, meal_id=None, participant_id=None, detail=None):
        """Append one audit row inside the caller's write transaction (SPEC phase4 A1–A3)."""
        allowed = _AUDIT_EVENTS.get(event)
        if allowed is None or detail not in allowed:
            raise AuthorityError('storage_error')
        db = self._db
        db.execute('''INSERT INTO account_audit_events
            (created_at,event,account_id,meal_id,participant_id,detail) VALUES (?,?,?,?,?,?)''',
            (self._now(), event, account_id, meal_id, participant_id, detail))
        newest = db.execute('SELECT last_insert_rowid()').fetchone()[0]
        if account_id is None:
            db.execute('''DELETE FROM account_audit_events WHERE account_id IS NULL AND id <= COALESCE(
                (SELECT id FROM account_audit_events WHERE account_id IS NULL
                 ORDER BY id DESC LIMIT 1 OFFSET ?), -1)''', (AUDIT_KEEP_ANONYMOUS,))
        else:
            failures = event == 'signin_failed'
            keep = AUDIT_KEEP_FAILURES_PER_ACCOUNT if failures else AUDIT_KEEP_OTHER_PER_ACCOUNT
            pool = "event='signin_failed'" if failures else "event!='signin_failed'"
            db.execute(f'''DELETE FROM account_audit_events WHERE account_id=? AND {pool} AND id <= COALESCE(
                (SELECT id FROM account_audit_events WHERE account_id=? AND {pool}
                 ORDER BY id DESC LIMIT 1 OFFSET ?), -1)''', (account_id, account_id, keep))
        if newest % AUDIT_TOTAL_CHECK_EVERY == 0:
            db.execute('''DELETE FROM account_audit_events WHERE id <= COALESCE(
                (SELECT id FROM account_audit_events ORDER BY id DESC LIMIT 1 OFFSET ?), -1)''',
                (AUDIT_KEEP_TOTAL,))

    def record_signin_failure(self, detail):
        """Record a Google sign-in failure that has no other write (SPEC phase4 §3.2, A1)."""
        _require(detail in _AUDIT_EVENTS['signin_failed'] and detail != 'password')
        self._run_write(lambda: self._audit('signin_failed', detail=detail))

    def admin_link_organizer(self, meal_id, account_id):
        """Bind a meal's organizer seat to an account; host CLI only (SPEC phase4 §4).

        The plan is recomputed inside the write transaction, so it cannot act on a
        state the dry run saw but that has since changed."""
        def body():
            plan = plan_organizer_link(self._db, meal_id, account_id)
            if plan.action == 'link':
                self._db.execute('''DELETE FROM account_meal_memberships
                    WHERE revoked=1 AND ((meal_id=? AND participant_id=?) OR (account_id=? AND meal_id=?))''',
                    (meal_id, plan.participant_id, account_id, meal_id))
                self._db.execute('''INSERT INTO account_meal_memberships
                    (account_id,meal_id,participant_id,associated_at,association_method,revoked)
                    VALUES (?,?,?,?,'admin_link',0)''', (account_id, meal_id, plan.participant_id, self._now()))
                # Someone new can now open this seat (SPEC transfer-screenshot T6).
                self._delete_seat_screenshots(meal_id, plan.participant_id)
                self._audit('admin_linked_organizer', account_id, meal_id=meal_id,
                            participant_id=plan.participant_id, detail='cli')
            return plan

        return self._run_write(body)

    def _issue_account_session_in_tx(self, account_id, session_ttl, *, created=False, device_label=None):
        token = identity.new_account_token()
        digest = identity.account_session_verifier(token)
        now = self._now()
        self._db.execute('DELETE FROM account_sessions WHERE account_id=? AND (revoked=1 OR expires_at<=?)',
                         (account_id, now))
        active = self._db.execute('''SELECT verifier FROM account_sessions WHERE account_id=?
            ORDER BY created_at, verifier''', (account_id,)).fetchall()
        for (old,) in active[:max(0, len(active) - (_ACCOUNT_SESSION_CAP - 1))]:
            self._db.execute('UPDATE account_sessions SET revoked=1 WHERE verifier=?', (old,))
        expires = now + session_ttl
        self._db.execute('''INSERT INTO account_sessions
            (verifier,account_id,created_at,expires_at,revoked,last_active_at,device_label) VALUES (?,?,?,?,0,?,?)''',
            (digest, account_id, now, expires, now, device_label))
        return AccountSessionGrant(account_id, token, expires, created)

    def _password_row(self, where, args):
        row = self._db.execute(f'''SELECT i.account_id, i.provider_subject, pw.scheme, pw.n, pw.r, pw.p,
                pw.salt, pw.hash, pw.version
            FROM account_identities i
            JOIN accounts a ON a.id=i.account_id
            JOIN account_passwords pw ON pw.account_id=i.account_id
            WHERE i.provider='password' AND a.status='active' AND {where}''', args).fetchone()
        if row is None:
            return None
        return row[0], row[1], identity.PasswordHash(row[2], row[3], row[4], row[5], row[6], row[7]), row[8]

    def _throttle_locked(self, key, now):
        row = self._db.execute('SELECT locked_until FROM account_login_throttle WHERE key=?', (key,)).fetchone()
        return row is not None and row[0] > now

    def _record_login_failure(self, key, now):
        row = self._db.execute('SELECT failures, window_start FROM account_login_throttle WHERE key=?',
                               (key,)).fetchone()
        if row is None or now - row[1] >= _LOGIN_WINDOW:
            failures, window_start = 1, now
        else:
            failures, window_start = row[0] + 1, row[1]
        locked_until = now + _LOGIN_LOCK if failures >= _LOGIN_MAX_FAILURES else 0
        if locked_until:
            failures, window_start = 0, now
        self._db.execute('''INSERT INTO account_login_throttle (key,failures,window_start,locked_until)
            VALUES (?,?,?,?) ON CONFLICT(key) DO UPDATE SET failures=?,window_start=?,locked_until=?''',
            (key, failures, window_start, locked_until, failures, window_start, locked_until))
        self._db.execute('DELETE FROM account_login_throttle WHERE locked_until<=? AND window_start<=?',
                         (now, now - _LOGIN_WINDOW))

    def register_password_account(self, email, password, display_name, *, session_ttl=ACCOUNT_SESSION_TTL,
                                  device_label=None):
        _device_label_ok(device_label)
        email = _identity_call(identity.normalize_email, email)
        password = _identity_call(identity.normalize_password, password)
        _text(display_name, 80)
        _session_ttl_ok(session_ttl)
        _identity_call(identity.check_password_policy, password, email)
        hashed = self._hash_password(password)

        def body():
            now = self._now()
            taken = self._db.execute('''SELECT 1 FROM account_identities
                WHERE provider='password' AND provider_subject=?''', (email,)).fetchone()
            _require(taken is None, 'account_exists')
            account_id = f'acct_{secrets.token_urlsafe(16)}'
            self._db.execute('''INSERT INTO accounts (id,email,email_verified_at,display_name,created_at,status)
                VALUES (?,?,NULL,?,?,'active')''', (account_id, email, display_name.strip(), now))
            self._db.execute('''INSERT INTO account_identities
                (id,account_id,provider,provider_subject,provider_email,created_at,last_used_at)
                VALUES (?,?,'password',?,?,?,?)''',
                (f'idn_{secrets.token_urlsafe(16)}', account_id, email, email, now, now))
            self._db.execute('''INSERT INTO account_passwords (account_id,scheme,n,r,p,salt,hash,updated_at)
                VALUES (?,?,?,?,?,?,?,?)''', (account_id, hashed.scheme, hashed.n, hashed.r, hashed.p,
                                               hashed.salt, hashed.hash, now))
            self._audit('account_created', account_id, detail='password')
            return self._issue_account_session_in_tx(account_id, session_ttl, created=True,
                                                     device_label=device_label)

        return self._run_write(body)

    def sign_in_with_password(self, email, password, *, session_ttl=ACCOUNT_SESSION_TTL, device_label=None):
        _device_label_ok(device_label)
        try:
            email = identity.normalize_email(email)
            password = identity.normalize_password(password)
        except identity.IdentityError:
            raise AuthorityError('invalid_credentials') from None
        _session_ttl_ok(session_ttl)
        key = identity.login_throttle_key(email)

        def read():
            now = self._now()
            return self._throttle_locked(key, now), self._password_row('i.provider_subject=?', (email,))

        locked, found = self._run_read(read)
        _require(not locked, 'login_throttled')
        # SPEC I9: hashing happens outside any transaction; an unknown email spends
        # the same work so the response time does not reveal which emails exist.
        if found is None:
            _identity_call(self._password_hasher.verify_dummy, password)
            ok = False
        else:
            ok = _identity_call(self._password_hasher.verify, password, found[2])
        upgraded = None
        if ok and self._password_hasher.needs_rehash(found[2]):
            upgraded = self._hash_password(password)

        def write():
            now = self._now()
            if self._throttle_locked(key, now):
                return 'locked'
            if not ok:
                self._record_login_failure(key, now)
                self._audit('signin_failed', found[0] if found is not None else None, detail='password')
                return 'failed'
            current = self._password_row('i.provider_subject=?', (email,))
            # SPEC I9: only a password change (version bump) voids this login; a
            # concurrent rehash of the same password does not.
            if current is None or current[0] != found[0] or current[3] != found[3]:
                return 'stale'
            self._db.execute('DELETE FROM account_login_throttle WHERE key=?', (key,))
            if upgraded is not None and self._password_hasher.needs_rehash(current[2]):
                self._db.execute('''UPDATE account_passwords SET scheme=?,n=?,r=?,p=?,salt=?,hash=?,updated_at=?
                    WHERE account_id=? AND version=?''', (upgraded.scheme, upgraded.n, upgraded.r, upgraded.p,
                                                          upgraded.salt, upgraded.hash, now, found[0], found[3]))
            self._db.execute('''UPDATE account_identities SET last_used_at=?
                WHERE provider='password' AND provider_subject=?''', (now, email))
            self._audit('signin_succeeded', found[0], detail='password')
            return self._issue_account_session_in_tx(found[0], session_ttl, device_label=device_label)

        result = self._run_write(write)
        _require(result != 'locked', 'login_throttled')
        _require(isinstance(result, AccountSessionGrant), 'invalid_credentials')
        return result

    def sign_in_with_verified_identity(self, provider, subject, *, email, email_verified, display_name,
                                       session_ttl=ACCOUNT_SESSION_TTL, device_label=None):
        """Sign in with an identity the caller has already verified (SPEC §10).

        Never links to an existing account by email (SPEC I8)."""
        _device_label_ok(device_label)
        _require(provider in _EXTERNAL_PROVIDERS)
        _require(type(subject) is str and 1 <= len(subject) <= 255
                 and re.fullmatch(r'[\x21-\x7e]+', subject) is not None)
        _require(type(email_verified) is bool)
        if email is not None:
            email = _identity_call(identity.normalize_email, email)
        _text(display_name, 80)
        _session_ttl_ok(session_ttl)

        def body():
            now = self._now()
            row = self._db.execute('''SELECT i.account_id, a.status FROM account_identities i
                JOIN accounts a ON a.id=i.account_id WHERE i.provider=? AND i.provider_subject=?''',
                (provider, subject)).fetchone()
            if row is not None:
                _require(row[1] == 'active', 'invalid_credentials')
                self._db.execute('''UPDATE account_identities SET last_used_at=?, provider_email=?
                    WHERE provider=? AND provider_subject=?''', (now, email, provider, subject))
                self._audit('signin_succeeded', row[0], detail=provider)
                return self._issue_account_session_in_tx(row[0], session_ttl, device_label=device_label)
            account_email = None
            if email is not None and email_verified:
                clash = self._db.execute('''SELECT 1 FROM accounts
                    WHERE email=? AND email_verified_at IS NOT NULL''', (email,)).fetchone()
                account_email = None if clash else email
            account_id = f'acct_{secrets.token_urlsafe(16)}'
            self._db.execute('''INSERT INTO accounts (id,email,email_verified_at,display_name,created_at,status)
                VALUES (?,?,?,?,?,'active')''',
                (account_id, account_email, now if account_email else None, display_name.strip(), now))
            self._db.execute('''INSERT INTO account_identities
                (id,account_id,provider,provider_subject,provider_email,created_at,last_used_at)
                VALUES (?,?,?,?,?,?,?)''',
                (f'idn_{secrets.token_urlsafe(16)}', account_id, provider, subject, email, now, now))
            self._audit('account_created', account_id, detail=provider)
            return self._issue_account_session_in_tx(account_id, session_ttl, created=True,
                                                     device_label=device_label)

        return self._run_write(body)

    def authenticate_account(self, credential):
        verifier = _account_verifier(credential)

        def read():
            row = self._db.execute('''SELECT a.id, a.display_name, a.email, a.email_verified_at,
                    s.last_active_at
                FROM account_sessions s JOIN accounts a ON a.id=s.account_id
                WHERE s.verifier=? AND s.revoked=0 AND s.expires_at>? AND a.status='active' ''',
                (verifier.digest, self._now())).fetchone()
            _require(row is not None, 'invalid_session')
            providers = tuple(sorted(r[0] for r in self._db.execute(
                'SELECT provider FROM account_identities WHERE account_id=?', (row[0],))))
            return row, providers

        row, providers = self._run_read(read)
        now = self._now()
        if now - row[4] >= _ACCOUNT_ACTIVITY_INTERVAL:
            # Best effort and outside any transaction: activity is informational,
            # so never wait on a contended write lock for it.
            try:
                self._db.execute('PRAGMA busy_timeout=0')
                try:
                    self._db.execute('UPDATE account_sessions SET last_active_at=? WHERE verifier=? AND revoked=0',
                                     (now, verifier.digest))
                finally:
                    self._db.execute('PRAGMA busy_timeout=1000')
            except sqlite3.Error:
                pass
        return AccountInfo(row[0], row[1], row[2], row[3] is not None, providers)

    def revoke_account_session(self, credential, *, audit=True):
        """Revoke one session. ``audit=False`` for the silent revocation of a token
        replaced by a fresh sign-in, which is not a sign-out (SPEC phase4 §3.2)."""
        verifier = _account_verifier(credential)

        def body():
            row = self._db.execute('SELECT account_id, expires_at FROM account_sessions WHERE verifier=? AND revoked=0',
                                   (verifier.digest,)).fetchone()
            _require(row is not None, 'invalid_session')
            self._db.execute('UPDATE account_sessions SET revoked=1 WHERE verifier=?', (verifier.digest,))
            # Only ending a live session is a sign-out; an expired one is just tidied away.
            if audit and row[1] > self._now():
                self._audit('signed_out', row[0])

        self._run_write(body)

    def revoke_all_account_sessions(self, credential):
        verifier = _account_verifier(credential)

        def body():
            account_id = self._account_for_session(verifier)
            revoked = self._db.execute('UPDATE account_sessions SET revoked=1 WHERE account_id=? AND revoked=0',
                                       (account_id,)).rowcount
            self._audit('signed_out_everywhere', account_id)
            return revoked

        return self._run_write(body)

    def list_account_sessions(self, credential):
        """The account's live sessions, current first (SPEC phase4 §5.2, D1–D2)."""
        verifier = _account_verifier(credential)

        def read():
            account_id = self._account_for_session(verifier)
            return self._db.execute('''SELECT verifier, device_label, created_at, last_active_at, expires_at
                FROM account_sessions WHERE account_id=? AND revoked=0 AND expires_at>?
                ORDER BY verifier=? DESC, last_active_at DESC, created_at DESC LIMIT ?''',
                (account_id, self._now(), verifier.digest, _ACCOUNT_SESSION_CAP)).fetchall()

        rows = self._run_read(read)
        sessions = [AccountSessionInfo(row[0] == verifier.digest,
                                       row[1] if row[1] in identity.DEVICE_LABELS else None,
                                       row[2], row[3], row[4]) for row in rows]
        sessions.sort(key=lambda s: not s.current)
        return tuple(sessions)

    def revoke_other_account_sessions(self, credential):
        """Sign out every other device; this session stays (SPEC phase4 §5.2, D3)."""
        verifier = _account_verifier(credential)

        def body():
            account_id = self._account_for_session(verifier)
            # Only live sessions count: an expired row is no signed-in device (review of PR #76).
            revoked = self._db.execute('''UPDATE account_sessions SET revoked=1
                WHERE account_id=? AND revoked=0 AND expires_at>? AND verifier!=?''',
                (account_id, self._now(), verifier.digest)).rowcount
            if revoked:
                self._audit('signed_out_other_devices', account_id)
            return revoked

        return self._run_write(body)

    def change_password(self, credential, current_password, new_password):
        verifier = _account_verifier(credential)
        try:
            current_password = identity.normalize_password(current_password)
        except identity.IdentityError:
            raise AuthorityError('invalid_credentials') from None
        new_password = _identity_call(identity.normalize_password, new_password)

        def read():
            now = self._now()
            account_id = self._account_for_session(verifier)
            found = self._password_row('i.account_id=?', (account_id,))
            _require(found is not None, 'no_password')
            key = identity.login_throttle_key(found[1])
            return found, key, self._throttle_locked(key, now)

        found, key, locked = self._run_read(read)
        _require(not locked, 'login_throttled')
        _identity_call(identity.check_password_policy, new_password, found[1])
        ok = _identity_call(self._password_hasher.verify, current_password, found[2])
        hashed = self._hash_password(new_password) if ok else None

        def write():
            now = self._now()
            if self._throttle_locked(key, now):
                return 'locked'
            if not ok:
                self._record_login_failure(key, now)
                return 'failed'
            account_id = self._account_for_session(verifier)
            current = self._password_row('i.account_id=?', (account_id,))
            if account_id != found[0] or current is None or current[3] != found[3]:
                return 'stale'
            self._db.execute('''UPDATE account_passwords SET scheme=?,n=?,r=?,p=?,salt=?,hash=?,updated_at=?,
                version=version+1 WHERE account_id=?''', (hashed.scheme, hashed.n, hashed.r, hashed.p,
                                                          hashed.salt, hashed.hash, now, account_id))
            self._db.execute('''UPDATE account_sessions SET revoked=1
                WHERE account_id=? AND revoked=0 AND verifier!=?''', (account_id, verifier.digest))
            self._db.execute('DELETE FROM account_login_throttle WHERE key=?', (key,))
            self._audit('password_changed', account_id)
            return 'ok'

        result = self._run_write(write)
        _require(result != 'locked', 'login_throttled')
        _require(result == 'ok', 'invalid_credentials')

    def begin_password_reset(self, email):
        """A new reset token for the password account with this email, or None when there is
        none or it has had enough links (SPEC password-reset R3, R6, R7). Never call it on a
        request thread: its timing depends on whether the account exists (R1)."""
        email = _identity_call(identity.normalize_email, email)

        def body():
            now = self._now()
            found = self._password_row('i.provider_subject=?', (email,))
            if found is None:
                return None
            self._db.execute('DELETE FROM account_password_resets WHERE created_at<=?', (now - 86400,))
            total, today, this_hour = self._db.execute('''SELECT COUNT(*),
                    COALESCE(SUM(account_id=?), 0), COALESCE(SUM(account_id=? AND created_at>?), 0)
                FROM account_password_resets''', (found[0], found[0], now - 3600)).fetchone()
            if total >= _RESETS_TOTAL_PER_DAY:
                logger.warning('Password reset links for the whole site have reached the daily limit')
                return None
            if this_hour >= _RESETS_PER_HOUR or today >= _RESETS_PER_DAY:
                return None
            token = identity.new_account_token()
            self._db.execute('''INSERT INTO account_password_resets
                (verifier,account_id,password_version,created_at,expires_at) VALUES (?,?,?,?,?)''',
                (identity.password_reset_verifier(token), found[0], found[3], now, now + PASSWORD_RESET_TTL))
            self._audit('password_reset_requested', found[0])
            return PasswordResetGrant(email, token)

        return self._run_write(body)

    def _password_reset_row(self, verifier):
        """The password row a live reset token is for. Unknown, expired, used and outdated
        tokens all fail the same way."""
        row = self._db.execute('''SELECT account_id, password_version FROM account_password_resets
            WHERE verifier=? AND expires_at>?''', (verifier, self._now())).fetchone()
        found = self._password_row('i.account_id=?', (row[0],)) if row is not None else None
        _require(found is not None and found[3] == row[1], 'invalid_reset_link')
        return found

    def check_password_reset(self, token):
        """Raise ``invalid_reset_link`` unless the token works. Lets the caller refuse a bad
        one before spending the shared hashing budget (R8)."""
        verifier = _identity_call(identity.password_reset_verifier, token)
        self._run_read(lambda: self._password_reset_row(verifier))

    def complete_password_reset(self, token, new_password):
        """Set a new password, end every session and return the account's email (R3, R5)."""
        verifier = _identity_call(identity.password_reset_verifier, token)
        found = self._run_read(lambda: self._password_reset_row(verifier))
        new_password = _identity_call(identity.normalize_password, new_password)
        _identity_call(identity.check_password_policy, new_password, found[1])
        hashed = self._hash_password(new_password)

        def write():
            account_id, email, _, version = self._password_reset_row(verifier)
            # Raising the version ends this token and every other one for the account.
            self._db.execute('''UPDATE account_passwords SET scheme=?,n=?,r=?,p=?,salt=?,hash=?,updated_at=?,
                version=version+1 WHERE account_id=? AND version=?''',
                (hashed.scheme, hashed.n, hashed.r, hashed.p, hashed.salt, hashed.hash, self._now(),
                 account_id, version))
            self._db.execute('UPDATE account_sessions SET revoked=1 WHERE account_id=? AND revoked=0', (account_id,))
            self._db.execute('DELETE FROM account_login_throttle WHERE key=?', (identity.login_throttle_key(email),))
            self._audit('password_reset', account_id)
            return email

        return self._run_write(write)

    def bind_meal_membership(self, account_credential, meal_credential, meal_id):
        """Attach the seat a guest session holds in ``meal_id`` to the account (SPEC I4).

        Possession of a live meal session is the only proof accepted. The guest
        session stays valid; the transport decides whether to clear its cookie."""
        account_verifier = _account_verifier(account_credential)
        _require(type(meal_credential) is str, 'invalid_session')
        meal_verifier = _verifier(meal_credential)
        _id(meal_id)

        def body():
            now = self._now()
            account_id = self._account_for_session(account_verifier)
            participant_id, organizer = self._authenticate(meal_verifier, meal_id)
            seat = self._db.execute('''SELECT account_id, revoked FROM account_meal_memberships
                WHERE meal_id=? AND participant_id=?''', (meal_id, participant_id)).fetchone()
            if seat is not None and seat[0] != account_id:
                # Another account holds this seat. Only a seat the organizer revoked
                # (and has since re-issued to this guest session) may change hands.
                _require(seat[1] == 1, 'membership_conflict')
                self._db.execute('DELETE FROM account_meal_memberships WHERE meal_id=? AND participant_id=?',
                                 (meal_id, participant_id))
            held = self._db.execute('''SELECT participant_id, revoked FROM account_meal_memberships
                WHERE account_id=? AND meal_id=?''', (account_id, meal_id)).fetchone()
            if held is None:
                self._db.execute('''INSERT INTO account_meal_memberships
                    (account_id,meal_id,participant_id,associated_at,association_method,revoked)
                    VALUES (?,?,?,?,'verified_link',0)''', (account_id, meal_id, participant_id, now))
                self._audit('seat_linked', account_id, meal_id=meal_id, participant_id=participant_id,
                            detail='verified_link')
            elif held[0] == participant_id:
                if held[1]:
                    self._db.execute('''UPDATE account_meal_memberships
                        SET revoked=0, associated_at=?, association_method='verified_link'
                        WHERE account_id=? AND meal_id=?''', (now, account_id, meal_id))
                    self._audit('seat_linked', account_id, meal_id=meal_id, participant_id=participant_id,
                                detail='verified_link')
            else:
                # One seat per account per meal (SPEC I5). A seat the organizer revoked
                # may be replaced by the new seat the organizer has since issued.
                _require(held[1] == 1, 'membership_conflict')
                self._db.execute('''UPDATE account_meal_memberships
                    SET participant_id=?, revoked=0, associated_at=?, association_method='verified_link'
                    WHERE account_id=? AND meal_id=?''', (participant_id, now, account_id, meal_id))
                self._audit('seat_linked', account_id, meal_id=meal_id, participant_id=participant_id,
                            detail='verified_link')
            return participant_id, bool(organizer)

        return self._run_write(body)

    def list_account_meals(self, credential, *, limit=MY_MEALS_LIMIT):
        """Meals saved to the signed-in account (SPEC my-meals §3).

        The account comes only from the session verifier, inside the same read
        transaction as the membership query (M1). Only live seats are listed: the
        membership is not revoked and the participant is active (M2), which is exactly
        what ``_authenticate`` accepts. The role is read from participants (M3)."""
        verifier = _account_verifier(credential)
        _require(type(limit) is int and 1 <= limit <= MY_MEALS_LIMIT, 'invalid_input')

        def body():
            account_id = self._account_for_session(verifier)
            rows = self._db.execute('''SELECT m.meal_id, p.id, p.name, p.organizer, m.associated_at,
                    (SELECT MIN(c.created_at) FROM organizer_claims c WHERE c.meal_id=m.meal_id) AS created_at
                FROM account_meal_memberships m
                JOIN participants p ON p.meal_id=m.meal_id AND p.id=m.participant_id
                WHERE m.account_id=? AND m.revoked=0 AND p.active=1
                ORDER BY COALESCE(created_at, m.associated_at) DESC, m.meal_id ASC
                LIMIT ?''', (account_id, limit + 1)).fetchall()
            truncated = len(rows) > limit
            return AccountMealList(tuple(self._account_meal_or_placeholder(row) for row in rows[:limit]), truncated)

        return self._run_read(body)

    def list_recent_diners(self, credential):
        """Names to suggest to the signed-in account (SPEC recent-diners)."""
        verifier = _account_verifier(credential)
        return self._run_read(lambda: self._recent_diners(self._account_for_session(verifier)))

    def set_diner_hidden(self, credential, name, hidden):
        """Stop or resume suggesting ``name`` to this account, and return the new list (H1-H5)."""
        key = diner_key(name)
        _require(type(hidden) is bool)
        verifier = _account_verifier(credential)

        def body():
            account_id = self._account_for_session(verifier)
            digest = hidden_diner_digest(account_id, key)
            if not hidden:
                self._db.execute('DELETE FROM account_hidden_diners WHERE account_id=? AND name_digest=?',
                                 (account_id, digest))
            elif key in past_diners(self._db, account_id, meals=-1):
                self._db.execute('INSERT OR IGNORE INTO account_hidden_diners VALUES (?,?,?)',
                                 (account_id, digest, self._now()))
                self._db.execute('''DELETE FROM account_hidden_diners WHERE account_id=? AND rowid NOT IN (
                    SELECT rowid FROM account_hidden_diners WHERE account_id=?
                    ORDER BY name_digest=? DESC, hidden_at DESC, rowid DESC LIMIT ?)''',
                    (account_id, account_id, digest, HIDDEN_DINERS_LIMIT))
            return self._recent_diners(account_id)

        return self._run_write(body)

    def _recent_diners(self, account_id):
        digests = {row[0] for row in self._db.execute(
            'SELECT name_digest FROM account_hidden_diners WHERE account_id=?', (account_id,))}
        names, hidden = [], []
        for key, name in past_diners(self._db, account_id).items():
            (hidden if hidden_diner_digest(account_id, key) in digests else names).append(name)
        return RecentDiners(tuple(names[:RECENT_DINERS_LIMIT]), tuple(hidden))

    def _account_meal_or_placeholder(self, row):
        """One meal whose stored state cannot be summarized must not hide the others.

        Storage errors still fail the whole read; only a meal whose figures cannot be
        computed (malformed state, a broken settlement invariant) is listed without them."""
        try:
            return self._account_meal(row)
        except (sqlite3.Error, AuthorityError):
            raise
        except Exception:
            meal_id, participant_id, participant_name, organizer, saved_at, created_at = row
            return AccountMeal(meal_id, participant_id, participant_name, bool(organizer), None, 0,
                               created_at, saved_at, 'unavailable', None, None)

    def _account_meal(self, row):
        meal_id, participant_id, participant_name, organizer, saved_at, created_at = row
        state = json.loads(self._db.execute('SELECT state FROM meals WHERE id=?', (meal_id,)).fetchone()[0])
        people = self._db.execute('SELECT id,name,organizer,active FROM participants WHERE meal_id=? ORDER BY id',
                                  (meal_id,)).fetchall()
        organizer_name = next((p[1] for p in people if p[2] and p[3]), None)
        receipt = state.get('receipt')
        receipt_total = receipt['total_sen'] if receipt is not None else None
        money = None
        if state['calculation'] is not None:
            settlement, balances = self._settlement_for(meal_id, state, people)
            mine = next((b for b in settlement.outstanding_net_balances if b.participant_id == participant_id), None)
            base = next((b for b in balances if b.participant_id == participant_id), None)
            money = AccountMealMoney(
                share_sen=base.consumption_sen if base else 0,
                paid_sen=base.contributed_sen if base else 0,
                outstanding_sen=mine.outstanding_net_balance_sen if mine else 0)
            status = 'settled' if settlement.is_settled else 'settling'
        elif receipt is None:
            status = 'setup'
        else:
            status = 'splitting'
        return AccountMeal(meal_id, participant_id, participant_name, bool(organizer), organizer_name,
                           sum(1 for p in people if p[3]), created_at, saved_at, status, receipt_total, money)

    def _settlement_for(self, meal_id, state, people):
        """The finalized meal's settlement, computed exactly as ``snapshot`` does."""
        names = {p[0]: p[1] for p in people}
        active = {p[0] for p in people if p[3]}
        contributions = tuple(PayerContributionRecord(
            contribution_id=r[0], command_id=r[1], participant_id=r[2],
            participant_name=names.get(r[2], r[2]), amount_sen=r[3], payment_method=r[4],
            created_at=r[5], created_by=r[6], status=r[7])
            for r in self._db.execute('''SELECT contribution_id, command_id, participant_id, amount_sen,
                    payment_method, created_at, created_by, status
                FROM payer_contributions WHERE meal_id=? ORDER BY created_at ASC, contribution_id ASC''',
                (meal_id,)))
        funding, balances = compute_net_balances(
            consumption_records=[(p['participant_id'], p['sen']) for p in state['calculation']['consumption']],
            participant_names=names,
            active_participants=active,
            active_contributions=contributions,
            receipt_total_sen=state['receipt']['total_sen'],
        )
        transfers = tuple(PeerTransferRecord(
            transfer_id=r[0], command_id=r[1], sender_id=r[2], receiver_id=r[3], amount_sen=r[4],
            note=r[5], created_at=r[6], created_by=r[7], status=r[8])
            for r in self._db.execute('''SELECT transfer_id, command_id, sender_id, receiver_id, amount_sen,
                    note, created_at, created_by, status
                FROM peer_transfers WHERE meal_id=? ORDER BY created_at ASC, transfer_id ASC''', (meal_id,)))
        settlement = compute_settlement(base_net_balances=balances, transfers=transfers,
                                        unfunded_sen=funding.unfunded_sen)
        return settlement, balances
