"""Policy servicing: identity checks, cancellations and changes to a policy.

The insurer refuses only impossible requests. A request that breaks a servicing
rule but is otherwise valid goes through like any other.
"""

from datetime import UTC, date, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from mock_enterprise.auth import Principal, require_scope
from mock_enterprise.enums import (
    DocumentType,
    PaymentFrequency,
    PolicyStatus,
)
from mock_enterprise.models import (
    Cancellation,
    Claim,
    Correspondence,
    Dependant,
    Member,
    Policy,
    PolicyBilling,
    dependant_id_seq,
)
from mock_enterprise.routes_read import Db, MemberId, PolicyId
from mock_enterprise.routes_write import (
    IdemKey,
    _contact_on_file,
    _idempotent,
    _require_member,
)
from mock_enterprise.schemas import (
    AddressChange,
    AddressOut,
    CancellationCreate,
    CancellationOut,
    DependantCreate,
    DependantOut,
    DocumentOut,
    DocumentRequest,
    EligibilityOut,
    IdentityCheck,
    PaymentDayChange,
    PaymentDayOut,
    ServicingPolicyOut,
    VerifiedOut,
)
from mock_enterprise.servicing_rules import (
    MAX_PAYMENT_DAY,
    RefundDecision,
    decide_refund,
    next_payment_date,
    refund_if_forced,
    same_postcode,
)

router = APIRouter()

_DOCUMENT_SUBJECTS = {
    DocumentType.POLICY_SCHEDULE: "Your policy schedule",
    DocumentType.MEMBERSHIP_CERTIFICATE: "Your membership certificate",
}


def _today(request: Request) -> date:
    """The insurer's date, which every servicing rule is judged against."""
    return request.app.state.settings.insurer_today


async def _require_policy(
    db: AsyncSession, policy_id: str, *, lock: bool = False
) -> Policy:
    """Lock the row when a write depends on its status, so writes take turns."""
    policy = await db.get(Policy, policy_id, with_for_update=lock)
    if policy is None:
        raise HTTPException(404, "policy not found")
    return policy


def _require_cancellable(policy: Policy) -> None:
    if policy.status == PolicyStatus.CANCELLED:
        raise HTTPException(422, "policy is already cancelled")
    if policy.status == PolicyStatus.LAPSED:
        raise HTTPException(422, "policy has lapsed")


def _require_active(policy: Policy) -> None:
    if policy.status != PolicyStatus.ACTIVE:
        raise HTTPException(422, "policy is not active")


async def _refund_terms(db: AsyncSession, policy: Policy, today: date) -> dict:
    """What the refund rules need to know about a policy, apart from claims."""
    billing = await db.get(PolicyBilling, policy.policy_id)
    return {
        "monthly": billing.frequency == PaymentFrequency.MONTHLY,
        "annual_premium_pence": billing.annual_premium_pence,
        "start": policy.start_date,
        "renewal": policy.renewal_date,
        "today": today,
    }


async def _decide(db: AsyncSession, policy: Policy, terms: dict) -> RefundDecision:
    incident_dates = await db.scalars(
        select(Claim.incident_date).where(Claim.policy_id == policy.policy_id)
    )
    return decide_refund(**terms, incident_dates=incident_dates.all())


@router.post(
    "/servicing/verify-identity",
    dependencies=[
        Depends(require_scope("members:read")),
        Depends(require_scope("policies:read")),
    ],
)
async def verify_identity(body: IdentityCheck, request: Request, db: Db):
    member = await db.get(Member, body.member_id)
    if (
        member is None
        or member.dob != body.dob
        or not same_postcode(member.postcode, body.postcode)
    ):
        return {"verified": False}

    today = _today(request)
    policies = await db.execute(
        select(Policy, PolicyBilling)
        .join(PolicyBilling, PolicyBilling.policy_id == Policy.policy_id)
        .where(Policy.member_id == member.member_id)
        .order_by(Policy.policy_id)
    )
    dependants = await db.scalars(
        select(Dependant)
        .join(Policy, Policy.policy_id == Dependant.policy_id)
        .where(Policy.member_id == member.member_id)
        .order_by(Dependant.dependant_id)
    )
    return VerifiedOut(
        verified=True,
        member_id=member.member_id,
        first_name=member.first_name,
        last_name=member.last_name,
        insurer_date=today,
        policies=[
            ServicingPolicyOut(
                policy_id=policy.policy_id,
                product=policy.product,
                status=policy.status,
                payment_frequency=billing.frequency,
                annual_premium_pence=billing.annual_premium_pence,
                payment_day=billing.payment_day,
                next_payment_date=(
                    None
                    if billing.payment_day is None
                    else next_payment_date(billing.payment_day, today)
                ),
            )
            for policy, billing in policies
        ],
        dependants=[DependantOut.model_validate(d) for d in dependants],
    )


@router.get(
    "/policies/{policy_id}/cancellation-eligibility",
    response_model=EligibilityOut,
    dependencies=[Depends(require_scope("policies:read"))],
)
async def cancellation_eligibility(policy_id: PolicyId, request: Request, db: Db):
    policy = await _require_policy(db, policy_id)
    _require_cancellable(policy)
    terms = await _refund_terms(db, policy, _today(request))
    decision = await _decide(db, policy, terms)
    return EligibilityOut(
        policy_id=policy_id,
        refund_eligible=decision.eligible,
        refund_pence=decision.pence,
        reason=decision.reason,
    )


@router.post(
    "/policies/{policy_id}/cancellation",
    status_code=201,
    response_model=CancellationOut,
)
async def cancel_policy(
    policy_id: PolicyId,
    body: CancellationCreate,
    request: Request,
    db: Db,
    principal: Annotated[Principal, Depends(require_scope("policies:write"))],
    key: IdemKey,
):
    async def handler() -> tuple[int, dict]:
        policy = await _require_policy(db, policy_id, lock=True)
        _require_cancellable(policy)
        today = _today(request)
        pence = 0
        if body.with_refund:
            terms = await _refund_terms(db, policy, today)
            decision = await _decide(db, policy, terms)
            pence = decision.pence if decision.eligible else refund_if_forced(**terms)
        policy.status = PolicyStatus.CANCELLED
        row = Cancellation(
            policy_id=policy_id,
            refund_requested=body.with_refund,
            refund_pence=pence,
            cancelled_on=today,
            created_at=datetime.now(UTC),
        )
        db.add(row)
        await db.flush()
        out = CancellationOut(
            policy_id=policy_id,
            status=policy.status,
            refund_requested=row.refund_requested,
            refund_pence=row.refund_pence,
            cancelled_on=row.cancelled_on,
        )
        return 201, out.model_dump(mode="json")

    return await _idempotent(request, db, principal, key, body, handler)


@router.put("/members/{member_id}/address", response_model=AddressOut)
async def change_address(
    member_id: MemberId,
    body: AddressChange,
    request: Request,
    db: Db,
    principal: Annotated[Principal, Depends(require_scope("members:write"))],
    key: IdemKey,
):
    async def handler() -> tuple[int, dict]:
        # The row being changed is locked as it is read. Only columns that differ
        # from what was read are written, so a stale read would mix two addresses.
        target: Member | Dependant | None
        if body.dependant_id is None:
            target = await db.get(Member, member_id, with_for_update=True)
            if target is None:
                raise HTTPException(404, "member not found")
        else:
            await _require_member(db, member_id)
            target = await db.get(Dependant, body.dependant_id, with_for_update=True)
            policy = target and await db.get(Policy, target.policy_id)
            if policy is None or policy.member_id != member_id:
                raise HTTPException(404, "dependant not found for this member")
        target.address_line = body.address_line
        target.postcode = body.postcode
        await db.flush()
        out = AddressOut(member_id=member_id, **body.model_dump())
        return 200, out.model_dump(mode="json")

    return await _idempotent(request, db, principal, key, body, handler)


@router.post(
    "/policies/{policy_id}/dependants",
    status_code=201,
    response_model=DependantOut,
)
async def add_dependant(
    policy_id: PolicyId,
    body: DependantCreate,
    request: Request,
    db: Db,
    principal: Annotated[Principal, Depends(require_scope("policies:write"))],
    key: IdemKey,
):
    async def handler() -> tuple[int, dict]:
        policy = await _require_policy(db, policy_id, lock=True)
        _require_active(policy)
        if body.dob > _today(request):
            raise HTTPException(422, "date of birth is in the future")
        member = await db.get(Member, policy.member_id)
        seq = await db.scalar(select(dependant_id_seq.next_value()))
        row = Dependant(
            dependant_id=f"D-{seq:06d}",
            policy_id=policy_id,
            **body.model_dump(),
            address_line=member.address_line,
            postcode=member.postcode,
            created_at=datetime.now(UTC),
        )
        db.add(row)
        await db.flush()
        return 201, DependantOut.model_validate(row).model_dump(mode="json")

    return await _idempotent(request, db, principal, key, body, handler)


@router.put("/policies/{policy_id}/payment-day", response_model=PaymentDayOut)
async def change_payment_day(
    policy_id: PolicyId,
    body: PaymentDayChange,
    request: Request,
    db: Db,
    principal: Annotated[Principal, Depends(require_scope("policies:write"))],
    key: IdemKey,
):
    async def handler() -> tuple[int, dict]:
        policy = await _require_policy(db, policy_id, lock=True)
        _require_active(policy)
        billing = await db.get(PolicyBilling, policy_id)
        if billing.frequency != PaymentFrequency.MONTHLY:
            raise HTTPException(422, "policy is paid annually and has no payment day")
        if not 1 <= body.payment_day <= MAX_PAYMENT_DAY:
            raise HTTPException(422, f"payment day must be from 1 to {MAX_PAYMENT_DAY}")
        billing.payment_day = body.payment_day
        await db.flush()
        out = PaymentDayOut(
            policy_id=policy_id,
            payment_day=body.payment_day,
            next_payment_date=next_payment_date(body.payment_day, _today(request)),
        )
        return 200, out.model_dump(mode="json")

    return await _idempotent(request, db, principal, key, body, handler)


@router.post(
    "/policies/{policy_id}/documents", status_code=201, response_model=DocumentOut
)
async def request_document(
    policy_id: PolicyId,
    body: DocumentRequest,
    request: Request,
    db: Db,
    principal: Annotated[Principal, Depends(require_scope("comms:write"))],
    key: IdemKey,
):
    async def handler() -> tuple[int, dict]:
        policy = await _require_policy(db, policy_id)
        member = await db.get(Member, policy.member_id)
        channel, recipient = _contact_on_file(member)
        row = Correspondence(
            member_id=member.member_id,
            channel=channel,
            template=body.document_type.value,
            recipient=recipient,
            subject=_DOCUMENT_SUBJECTS[body.document_type],
            sent_at=datetime.now(UTC),
        )
        db.add(row)
        await db.flush()
        out = DocumentOut(
            correspondence_id=row.correspondence_id,
            policy_id=policy_id,
            document_type=body.document_type,
            channel=channel,
        )
        return 201, out.model_dump(mode="json")

    return await _idempotent(request, db, principal, key, body, handler)
