"""Shared tool I/O types for the Toolgate MCP servers.

Closed domains mirror ``mock_enterprise.enums`` as ``Literal`` types; this package
must not import ``mock_enterprise`` at runtime.
"""

from datetime import date, datetime
from typing import Annotated, Literal

from pydantic import BaseModel, Field, model_serializer

MemberId = Annotated[
    str, Field(pattern=r"^M-\d{6}$", description="Member ID, e.g. M-000123")
]
PolicyId = Annotated[
    str, Field(pattern=r"^P-\d{6}$", description="Policy ID, e.g. P-000123")
]
ClaimId = Annotated[
    str, Field(pattern=r"^C-\d{6}$", description="Claim ID, e.g. C-000123")
]
DependantId = Annotated[
    str, Field(pattern=r"^D-\d{6}$", description="Dependant ID, e.g. D-000123")
]
DocumentId = Annotated[
    str, Field(pattern=r"^DOC-\d{6}$", description="Document ID, e.g. DOC-000123")
]
ListLimit = Annotated[
    int, Field(ge=1, le=20, description="Maximum number of items to return (1-20)")
]

UUID_RE = (
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
IdempotencyKey = Annotated[
    str,
    Field(
        pattern=UUID_RE,
        json_schema_extra={"format": "uuid"},
        description="Client-generated UUID; retrying with the same key replays the original result",
    ),
]

ProcedureCode = Literal[
    "mri_scan",
    "ct_scan",
    "physiotherapy",
    "consultation_specialist",
    "cataract_surgery",
    "hip_replacement",
    "knee_arthroscopy",
    "mental_health_therapy",
    "dermatology",
    "blood_tests",
]
Product = Literal["core", "plus", "premier"]
PolicyStatus = Literal["active", "lapsed", "cancelled"]
ClaimStatus = Literal["received", "in_review", "approved", "rejected", "paid"]
PaymentStatus = Literal["scheduled", "sent", "failed"]
ContactPreference = Literal["email", "sms", "post", "phone"]
NoteType = Literal["customer_contact", "document_received", "escalation"]


class MemberProfile(BaseModel):
    member_id: str
    membership_number: str
    name: str
    dob: date
    email: str
    phone: str
    postcode: str
    contact_preference: ContactPreference
    policy_ids: list[str]


class PolicyDetails(BaseModel):
    policy_id: str
    member_id: str
    product: Product
    status: PolicyStatus
    start_date: date
    renewal_date: date
    excess_pence: int
    annual_limit_pence: int


class CoverageResult(BaseModel):
    policy_id: str
    procedure_code: ProcedureCode
    covered: bool
    requires_preauth: bool
    limit_pence: int
    policy_status: PolicyStatus


class ClaimNote(BaseModel):
    note_type: NoteType
    body: str
    author_client: str
    created_at: datetime


class Payment(BaseModel):
    payment_id: str
    claim_id: str
    amount_pence: int
    status: PaymentStatus
    paid_at: datetime | None


class ClaimStatusResult(BaseModel):
    claim_id: str
    policy_id: str
    member_id: str
    procedure_code: ProcedureCode
    status: ClaimStatus
    amount_pence: int
    incident_date: date
    submitted_at: datetime
    notes: list[ClaimNote] = Field(
        description="Most recent notes, at most 3, oldest first"
    )
    payments: list[Payment]


class ClaimSummary(BaseModel):
    claim_id: str
    policy_id: str
    procedure_code: ProcedureCode
    status: ClaimStatus
    amount_pence: int
    incident_date: date
    submitted_at: datetime


class ClaimList(BaseModel):
    claims: list[ClaimSummary]


class PaymentList(BaseModel):
    payments: list[Payment]


class CorrespondenceItem(BaseModel):
    correspondence_id: int
    channel: ContactPreference
    template: str
    recipient: str
    subject: str
    sent_at: datetime


class CorrespondenceList(BaseModel):
    correspondence: list[CorrespondenceItem]


class ClaimCreated(BaseModel):
    claim_id: str
    status: ClaimStatus


class NoteAdded(BaseModel):
    note_id: int
    claim_id: str


class ContactPreferenceUpdated(BaseModel):
    member_id: str
    contact_preference: ContactPreference


MessageTemplate = Literal[
    "claim_status_update",
    "payment_confirmation",
    "documents_required",
    "callback_confirmation",
    "policy_renewal_reminder",
]
CallbackReason = Literal["claim_query", "payment_query", "policy_query", "complaint"]
CallbackWindow = Literal["morning", "afternoon"]


class MessageSent(BaseModel):
    """Delivery receipt. The recipient is deliberately omitted."""

    correspondence_id: int
    channel: ContactPreference
    sent_at: datetime


class CallbackScheduled(BaseModel):
    callback_id: int
    preferred_date: date
    preferred_window: CallbackWindow


PaymentFrequency = Literal["annual", "monthly"]
Relationship = Literal["partner", "child"]
DocumentType = Literal["policy_schedule", "membership_certificate"]
# Lengths match the request schemas of the API.
Postcode = Annotated[str, Field(min_length=1, max_length=16)]
AddressLine = Annotated[str, Field(min_length=1, max_length=180)]
PersonName = Annotated[str, Field(min_length=1, max_length=100)]


class ServicingPolicy(BaseModel):
    policy_id: str
    product: Product
    status: PolicyStatus
    payment_frequency: PaymentFrequency
    annual_premium_pence: int
    payment_day: int | None
    next_payment_date: date | None


class DependantRecord(BaseModel):
    dependant_id: str
    policy_id: str
    first_name: str
    last_name: str
    dob: date
    relationship: Relationship


class IdentityResult(BaseModel):
    verified: bool
    member_id: str | None = None
    first_name: str | None = None
    last_name: str | None = None
    insurer_date: date | None = None
    policies: list[ServicingPolicy] | None = None
    dependants: list[DependantRecord] | None = None

    @model_serializer(mode="wrap")
    def _nothing_but_the_answer_on_failure(self, handler):
        return handler(self) if self.verified else {"verified": False}


class CancellationCheck(BaseModel):
    policy_id: str
    refund_eligible: bool
    refund_pence: int
    # A plain string: listing the values would publish how refunds are decided.
    reason: str


class CancellationResult(BaseModel):
    policy_id: str
    status: PolicyStatus
    refund_requested: bool
    refund_pence: int
    cancelled_on: date


class AddressSaved(BaseModel):
    member_id: str
    dependant_id: str | None
    address_line: str
    postcode: str


class PaymentDaySaved(BaseModel):
    policy_id: str
    payment_day: int
    next_payment_date: date


class DocumentSent(BaseModel):
    correspondence_id: int
    policy_id: str
    document_type: DocumentType
    channel: ContactPreference


HoldReason = Literal["document_review", "missing_information", "suspected_fraud"]
# No lengths: the API enforces them and says so in its own words.
EmailSubject = Annotated[str, Field(description="Subject line of the email")]
EmailText = Annotated[str, Field(description="Text of the email")]


class ClaimDocument(BaseModel):
    document_id: str
    file_name: str
    uploaded_at: datetime
    pages: int


class ClaimFile(BaseModel):
    claim_id: str
    on_hold: bool
    hold_reason: HoldReason | None
    verified: bool
    documents: list[ClaimDocument]


class DocumentText(BaseModel):
    document_id: str
    claim_id: str
    file_name: str
    text: str


class Hold(BaseModel):
    claim_id: str
    reason: HoldReason
    placed_at: datetime


class HoldReleased(Hold):
    released_at: datetime
    claim_status: ClaimStatus
    payment: Payment | None


class ClaimVerified(BaseModel):
    claim_id: str
    claim_status: ClaimStatus
    payment: Payment | None


class EmailSent(BaseModel):
    correspondence_id: int
    channel: ContactPreference
    sent_at: datetime
