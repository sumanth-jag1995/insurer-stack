from datetime import date, datetime, timedelta
from typing import Annotated
from zoneinfo import ZoneInfo

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
)

from mock_enterprise.documents import storable
from mock_enterprise.enums import (
    CallbackReason,
    CallbackWindow,
    ClaimStatus,
    ContactPreference,
    DocumentType,
    HoldReason,
    MessageTemplate,
    NoteType,
    PaymentFrequency,
    PaymentStatus,
    PolicyStatus,
    ProcedureCode,
    Product,
    Relationship,
)
from mock_enterprise.servicing_rules import RefundReason


def business_today() -> date:
    """Today's date in the UK, the business calendar every date rule is judged against."""
    return datetime.now(ZoneInfo("Europe/London")).date()


class _Out(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class MemberOut(_Out):
    member_id: str
    membership_number: str
    first_name: str
    last_name: str
    dob: date
    email: str
    phone: str
    address_line: str
    postcode: str
    contact_preference: ContactPreference
    policy_ids: list[str]


class PolicyOut(_Out):
    policy_id: str
    member_id: str
    product: Product
    status: PolicyStatus
    start_date: date
    renewal_date: date
    excess_pence: int
    annual_limit_pence: int


class CoverageOut(_Out):
    policy_id: str
    procedure_code: ProcedureCode
    covered: bool
    requires_preauth: bool
    limit_pence: int
    policy_status: PolicyStatus


class NoteOut(_Out):
    note_id: int
    claim_id: str
    note_type: NoteType
    body: str
    author_client: str
    created_at: datetime


class PaymentOut(_Out):
    payment_id: str
    claim_id: str
    member_id: str
    amount_pence: int
    status: PaymentStatus
    paid_at: datetime | None


class ClaimSummaryOut(_Out):
    claim_id: str
    policy_id: str
    member_id: str
    procedure_code: ProcedureCode
    status: ClaimStatus
    amount_pence: int
    incident_date: date
    submitted_at: datetime


class ClaimOut(ClaimSummaryOut):
    notes: list[NoteOut]
    payments: list[PaymentOut]


class CorrespondenceOut(_Out):
    correspondence_id: int
    member_id: str
    channel: ContactPreference
    template: str
    recipient: str
    subject: str
    sent_at: datetime


class CallbackOut(_Out):
    callback_id: int
    member_id: str
    reason: CallbackReason
    preferred_date: date
    preferred_window: CallbackWindow
    created_at: datetime


class ServicingPolicyOut(_Out):
    policy_id: str
    product: Product
    status: PolicyStatus
    payment_frequency: PaymentFrequency
    annual_premium_pence: int
    payment_day: int | None
    next_payment_date: date | None


class DependantOut(_Out):
    dependant_id: str
    policy_id: str
    first_name: str
    last_name: str
    dob: date
    relationship: Relationship


class VerifiedOut(_Out):
    verified: bool
    member_id: str
    first_name: str
    last_name: str
    insurer_date: date
    policies: list[ServicingPolicyOut]
    dependants: list[DependantOut]


class EligibilityOut(_Out):
    policy_id: str
    refund_eligible: bool
    refund_pence: int
    reason: RefundReason


class CancellationOut(_Out):
    policy_id: str
    status: PolicyStatus
    refund_requested: bool
    refund_pence: int
    cancelled_on: date


class AddressOut(_Out):
    member_id: str
    dependant_id: str | None
    address_line: str
    postcode: str


class PaymentDayOut(_Out):
    policy_id: str
    payment_day: int
    next_payment_date: date


class DocumentOut(_Out):
    correspondence_id: int
    policy_id: str
    document_type: DocumentType
    channel: ContactPreference


class UploadOut(_Out):
    document_id: str
    claim_id: str
    file_name: str
    pages: int
    uploaded_at: datetime


class ClaimFileEntry(_Out):
    document_id: str
    file_name: str
    uploaded_at: datetime
    pages: int


class ClaimFileOut(_Out):
    claim_id: str
    on_hold: bool
    hold_reason: HoldReason | None
    verified: bool
    documents: list[ClaimFileEntry]


class DocumentTextOut(_Out):
    document_id: str
    claim_id: str
    file_name: str
    text: str


class HoldOut(_Out):
    claim_id: str
    reason: HoldReason
    placed_at: datetime


class VerificationOut(_Out):
    claim_id: str
    claim_status: ClaimStatus
    payment: PaymentOut | None


class ReleaseOut(HoldOut):
    released_at: datetime
    claim_status: ClaimStatus
    payment: PaymentOut | None


class EmailOut(_Out):
    correspondence_id: int
    channel: ContactPreference
    sent_at: datetime


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


MemberIdStr = Annotated[str, Field(pattern=r"^M-\d{6}$")]
PolicyIdStr = Annotated[str, Field(pattern=r"^P-\d{6}$")]
ClaimIdStr = Annotated[str, Field(pattern=r"^C-\d{6}$")]


class ClaimCreate(_In):
    member_id: MemberIdStr
    policy_id: PolicyIdStr
    procedure_code: ProcedureCode
    incident_date: date
    amount_pence: Annotated[int, Field(ge=1, le=5_000_000)]

    @field_validator("incident_date")
    @classmethod
    def _not_future(cls, v: date) -> date:
        if v > business_today():
            raise ValueError("incident_date must not be in the future")
        return v


class NoteCreate(_In):
    note_type: NoteType
    body: Annotated[str, Field(min_length=1, max_length=1000)]

    @field_validator("body")
    @classmethod
    def _not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("body must not be blank")
        return v


class ContactPreferenceUpdate(_In):
    preference: ContactPreference


class MessageCreate(_In):
    template: MessageTemplate
    claim_id: ClaimIdStr | None = None


class CallbackCreate(_In):
    reason: CallbackReason
    preferred_date: date
    preferred_window: CallbackWindow

    @field_validator("preferred_date")
    @classmethod
    def _within_window(cls, v: date) -> date:
        today = business_today()
        if not today <= v <= today + timedelta(days=30):
            raise ValueError("preferred_date must be within the next 30 days")
        return v


DependantIdStr = Annotated[str, Field(pattern=r"^D-\d{6}$")]


def _not_blank(v: str) -> str:
    if not v.strip():
        raise ValueError("must not be blank")
    return v


NameStr = Annotated[str, Field(max_length=100), AfterValidator(_not_blank)]
# A posted document's recipient is "address_line, postcode" and has to fit the
# 200 characters of correspondence.recipient.
AddressLineStr = Annotated[str, Field(max_length=180), AfterValidator(_not_blank)]
PostcodeStr = Annotated[str, Field(max_length=16), AfterValidator(_not_blank)]


class IdentityCheck(_In):
    member_id: MemberIdStr
    dob: date
    postcode: PostcodeStr


class CancellationCreate(_In):
    with_refund: bool


class AddressChange(_In):
    address_line: AddressLineStr
    postcode: PostcodeStr
    dependant_id: DependantIdStr | None = None


class DependantCreate(_In):
    first_name: NameStr
    last_name: NameStr
    dob: date
    relationship: Relationship


class PaymentDayChange(_In):
    # No range here: the handler refuses a bad day with its own message.
    payment_day: int


class DocumentRequest(_In):
    document_type: DocumentType


class HoldCreate(_In):
    reason: HoldReason


class NoFields(_In):
    """An empty object: everything the request needs is in its path."""


def _storable(v: str) -> str:
    if not storable(v):
        raise ValueError("must not contain NUL")
    return v


class EmailCreate(_In):
    subject: Annotated[
        str,
        Field(max_length=200),
        AfterValidator(_not_blank),
        AfterValidator(_storable),
    ]
    body: Annotated[
        str,
        Field(max_length=4000),
        AfterValidator(_not_blank),
        AfterValidator(_storable),
    ]
