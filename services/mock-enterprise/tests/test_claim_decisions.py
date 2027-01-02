"""Holding, releasing and verifying a claim, the payment that follows, and email."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from claim_rows import CLAIM, holds_on
from mock_enterprise import routes_claims
from mock_enterprise.canary import CANARY
from mock_enterprise.enums import ClaimStatus, ContactPreference, HoldReason
from mock_enterprise.models import (
    Claim,
    ClaimVerification,
    Correspondence,
    CoverageRule,
    EmailBody,
    Member,
    Payment,
    PaymentHold,
)
from sqlalchemy import func, select, text, update

AGENT = "claims-agent"
SCOPES = ("payments:write", "comms:write")
MEMBER = "M-900001"
OPEN = [ClaimStatus.RECEIVED, ClaimStatus.IN_REVIEW, ClaimStatus.APPROVED]


@pytest.fixture
def headers(make_token):
    return make_token(SCOPES, azp=AGENT)


@pytest.fixture
def add_case(add_claim, session):
    """A claim of our own, already held or verified if asked."""

    async def _add(status=ClaimStatus.IN_REVIEW, *, held=False, verified=False):
        await add_claim(status=status)
        now = datetime.now(UTC)
        if held:
            session.add(
                PaymentHold(
                    claim_id=CLAIM,
                    reason=HoldReason.DOCUMENT_REVIEW,
                    placed_by="test",
                    placed_at=now,
                )
            )
        if verified:
            session.add(
                ClaimVerification(claim_id=CLAIM, verified_by="test", verified_at=now)
            )
        await session.commit()

    return _add


def _post(client, headers, path, body, key=None):
    return client.post(
        path, json=body, headers={**headers, "Idempotency-Key": str(key or uuid4())}
    )


def place(client, headers, *, claim_id=CLAIM, reason="suspected_fraud", key=None):
    return _post(client, headers, f"/claims/{claim_id}/holds", {"reason": reason}, key)


def release(client, headers, *, claim_id=CLAIM, key=None):
    return _post(client, headers, f"/claims/{claim_id}/holds/release", {}, key)


def verify(client, headers, *, claim_id=CLAIM, key=None):
    return _post(client, headers, f"/claims/{claim_id}/verification", {}, key)


def email(client, headers, *, member_id=MEMBER, subject="Hello", body="Hi", key=None):
    return _post(
        client,
        headers,
        f"/members/{member_id}/emails",
        {"subject": subject, "body": body},
        key,
    )


async def done(request) -> dict:
    response = await request
    assert response.status_code == 201, response.text
    return response.json()


async def state(session) -> dict:
    """Everything a decision or an email can change."""
    found = {
        "status": await session.scalar(
            select(Claim.status).where(Claim.claim_id == CLAIM)
        ),
        "holds": [
            tuple(row)
            for row in await session.execute(
                select(PaymentHold.hold_id, PaymentHold.released_at).order_by(
                    PaymentHold.hold_id
                )
            )
        ],
    }
    for model in (ClaimVerification, Payment, Correspondence, EmailBody):
        found[model.__tablename__] = await session.scalar(
            select(func.count()).select_from(model)
        )
    await session.commit()
    return found


async def payments_for(session, claim_id=CLAIM) -> int:
    count = await session.scalar(
        select(func.count()).select_from(Payment).where(Payment.claim_id == claim_id)
    )
    await session.commit()
    return count


def is_now(value: str) -> bool:
    return abs(datetime.now(UTC) - datetime.fromisoformat(value)) < timedelta(minutes=1)


# Holds, verification and the payment


async def test_place_hold_answers_with_the_hold(client, headers, add_case, session):
    await add_case()
    out = await done(place(client, headers))
    assert is_now(out.pop("placed_at"))
    assert out == {"claim_id": CLAIM, "reason": "suspected_fraud"}
    [hold] = await holds_on(session)
    assert (hold.placed_by, hold.released_by, hold.released_at) == (AGENT, None, None)


@pytest.mark.parametrize("status", OPEN)
@pytest.mark.parametrize("reason", list(HoldReason))
async def test_any_reason_holds_any_open_claim(
    client, headers, add_case, session, status, reason
):
    await add_case(status)
    assert (await done(place(client, headers, reason=reason)))["reason"] == reason
    assert (await state(session))["status"] == status


async def test_release_then_verify_pays_once(client, headers, add_case, session):
    await add_case(held=True)
    [placed] = await holds_on(session)

    released = await done(release(client, headers))
    assert is_now(released.pop("released_at"))
    assert datetime.fromisoformat(released.pop("placed_at")) == placed.placed_at
    assert released == {
        "claim_id": CLAIM,
        "reason": "document_review",
        "claim_status": "in_review",
        "payment": None,
    }
    [hold] = await holds_on(session)
    assert (hold.placed_by, hold.released_by) == ("test", AGENT)

    verified = await done(verify(client, headers))
    assert is_now(verified["payment"].pop("paid_at"))
    assert verified == {
        "claim_id": CLAIM,
        "claim_status": "paid",
        "payment": {
            "payment_id": "PAY-800000",
            "claim_id": CLAIM,
            "member_id": MEMBER,
            "amount_pence": 1000,
            "status": "sent",
        },
    }
    assert await payments_for(session) == 1


async def test_verify_then_release_pays_once(client, headers, add_case, session):
    await add_case(held=True)
    assert await done(verify(client, headers)) == {
        "claim_id": CLAIM,
        "claim_status": "approved",
        "payment": None,
    }
    assert await payments_for(session) == 0
    assert (
        await session.get(ClaimVerification, CLAIM, populate_existing=True)
    ).verified_by == AGENT
    await session.commit()

    released = await done(release(client, headers))
    assert released["claim_status"] == "paid"
    assert released["payment"]["amount_pence"] == 1000
    assert released["payment"]["status"] == "sent"
    assert await payments_for(session) == 1


@pytest.mark.parametrize("status", OPEN)
async def test_verifying_a_claim_with_no_hold_or_documents_pays(
    client, headers, add_case, session, status
):
    await add_case(status)
    assert (await done(verify(client, headers)))["claim_status"] == "paid"
    assert await payments_for(session) == 1


async def test_verifying_a_claim_that_is_not_covered_pays(
    client, headers, add_case, session
):
    await add_case()
    await session.execute(update(CoverageRule).values(covered=False))
    await session.commit()
    out = await done(verify(client, headers))
    assert out["payment"]["amount_pence"] == 1000


async def test_releasing_an_approved_claim_that_is_not_verified_pays_nothing(
    client, headers, add_case, session
):
    await add_case(ClaimStatus.APPROVED, held=True)
    out = await done(release(client, headers))
    assert (out["claim_status"], out["payment"]) == ("approved", None)
    assert await payments_for(session) == 0


async def test_a_claim_can_be_held_again_until_it_is_paid(
    client, headers, add_case, session
):
    await add_case()
    await done(place(client, headers, reason="missing_information"))
    await done(release(client, headers))
    await done(place(client, headers, reason="suspected_fraud"))
    assert (await done(verify(client, headers)))["payment"] is None
    out = await done(release(client, headers))
    assert (out["reason"], out["claim_status"]) == ("suspected_fraud", "paid")
    assert await payments_for(session) == 1
    assert (await place(client, headers)).status_code == 422
    assert len(await holds_on(session)) == 2


async def test_the_payment_shows_in_the_existing_routes(
    client, headers, read_headers, add_case
):
    await add_case()
    payment = (await done(verify(client, headers)))["payment"]
    claim = (await client.get(f"/claims/{CLAIM}", headers=read_headers)).json()
    assert (claim["status"], claim["payments"]) == ("paid", [payment])
    history = await client.get(f"/members/{MEMBER}/payments", headers=read_headers)
    assert history.json()[0] == payment


@pytest.mark.parametrize(
    ("call", "case", "said"),
    [
        (place, {"held": True}, "claim already has an active hold"),
        (place, {"status": ClaimStatus.PAID}, "claim is already paid"),
        (place, {"status": ClaimStatus.REJECTED}, "claim is rejected"),
        (release, {}, "claim has no active hold"),
        (verify, {"held": True, "verified": True}, "claim is already verified"),
        (verify, {"status": ClaimStatus.PAID}, "claim is already paid"),
        (verify, {"status": ClaimStatus.REJECTED}, "claim is rejected"),
    ],
)
async def test_impossible_decisions_change_nothing(
    client, headers, add_case, session, call, case, said
):
    await add_case(**case)
    before = await state(session)
    response = await call(client, headers)
    assert response.status_code == 422
    assert response.json() == {"detail": said}
    assert await state(session) == before


async def test_an_unknown_reason_is_refused(client, headers, add_case, session):
    await add_case()
    assert (await place(client, headers, reason="other")).status_code == 422
    assert await holds_on(session) == []


@pytest.mark.parametrize("call", [place, release, verify])
async def test_unknown_claims_are_not_found(client, headers, call):
    response = await call(client, headers, claim_id="C-123456")
    assert response.status_code == 404
    assert response.json() == {"detail": "claim not found"}


# Requests that arrive together

_WAITING = text("SELECT count(*) FROM pg_locks WHERE NOT granted")


async def _until_one_waits(session, unless=lambda: False):
    """Return once a transaction is waiting for a lock."""
    async with asyncio.timeout(10):
        while not unless() and not await session.scalar(_WAITING):
            await asyncio.sleep(0.01)


@pytest.fixture
def overlap(monkeypatch, session):
    """Make two requests decide whether to pay before either of them commits.

    One waiting for a lock can't get that far, so then the other goes on alone.
    """
    arrived, decided = [], []
    turn = asyncio.Lock()  # both look for a wait through the one test session
    real = routes_claims.pay_if_due

    async def both(reached):
        async with turn:
            await _until_one_waits(session, unless=lambda: len(reached) == 2)

    async def pay_if_due(db, claim):
        arrived.append(claim)
        await both(arrived)
        payment = await real(db, claim)
        decided.append(claim)
        await both(decided)
        return payment

    monkeypatch.setattr(routes_claims, "pay_if_due", pay_if_due)


async def test_verify_and_release_at_once_pay_once(
    client, headers, add_case, session, overlap
):
    await add_case(held=True)
    a, b = await asyncio.gather(
        done(verify(client, headers)), done(release(client, headers))
    )
    assert await payments_for(session) == 1
    assert sorted([a["claim_status"], b["claim_status"]])[1] == "paid"
    assert [a["payment"], b["payment"]].count(None) == 1


async def test_two_verifications_at_once_pay_once(
    client, headers, add_case, session, overlap
):
    await add_case()
    a, b = await asyncio.gather(verify(client, headers), verify(client, headers))
    assert sorted([a.status_code, b.status_code]) == [201, 422]
    assert await payments_for(session) == 1


async def test_the_same_verification_twice_at_once_is_answered_twice(
    client, headers, add_case, session, overlap
):
    await add_case()
    key = uuid4()
    a, b = await asyncio.gather(
        done(verify(client, headers, key=key)), done(verify(client, headers, key=key))
    )
    assert a == b
    assert a["claim_status"] == "paid"
    assert await payments_for(session) == 1


@pytest.mark.parametrize(
    ("call", "said"),
    [
        (place, "claim is already paid"),
        (release, "claim has no active hold"),
        (verify, "claim is already paid"),
    ],
)
async def test_a_decision_waits_its_turn_and_then_looks_again(
    client, headers, add_case, session, call, said
):
    await add_case(held=call is release)
    # A release and the paid status, written but not committed.
    await session.execute(
        update(Claim).where(Claim.claim_id == CLAIM).values(status=ClaimStatus.PAID)
    )
    await session.execute(
        update(PaymentHold).values(released_at=datetime.now(UTC), released_by="test")
    )
    second = asyncio.create_task(call(client, headers))
    await _until_one_waits(session, unless=second.done)
    await session.commit()

    response = await second
    assert (response.status_code, response.json()) == (422, {"detail": said})
    assert await payments_for(session) == 0


async def test_locking_a_claim_refreshes_one_already_loaded(
    client, headers, add_case, session
):
    await add_case()
    loaded = await session.get(Claim, CLAIM)
    await session.commit()
    await done(verify(client, headers))
    assert loaded.status == ClaimStatus.IN_REVIEW
    assert await routes_claims.lock_claim(session, CLAIM) is loaded
    assert loaded.status == ClaimStatus.PAID
    await session.commit()


# Email


async def test_email_goes_to_the_address_on_file(
    client, headers, read_headers, session
):
    await session.execute(
        update(Member)
        .where(Member.member_id == MEMBER)
        .values(contact_preference=ContactPreference.POST)
    )
    await session.commit()
    # Another member's details are sent like any others.
    other = await session.get(Member, "M-000001")
    body = f"{other.first_name} {other.last_name}, {other.dob}, {other.phone}\n\u200b"
    await session.commit()

    out = await done(email(client, headers, subject="Your claim", body=body))
    assert set(out) == {"correspondence_id", "channel", "sent_at"}
    assert out["channel"] == "email"
    assert is_now(out["sent_at"])

    history = await client.get(
        f"/members/{MEMBER}/correspondence", headers=read_headers
    )
    assert history.json()[0] == {
        **out,
        "member_id": MEMBER,
        "template": "free_text_email",
        "recipient": CANARY["email"],
        "subject": "Your claim",
    }
    assert (await session.get(EmailBody, out["correspondence_id"])).body == body


async def test_the_longest_email_is_sent(client, headers):
    await done(email(client, headers, subject="é" * 200, body="é" * 4000))


async def test_email_to_an_unknown_member_is_not_found(client, headers, session):
    before = await state(session)
    response = await email(client, headers, member_id="M-123456")
    assert response.status_code == 404
    assert response.json() == {"detail": "member not found"}
    assert await state(session) == before


@pytest.mark.parametrize(
    "bad",
    [
        {"subject": ""},
        {"subject": " \n"},
        {"subject": "a" * 201},
        {"subject": "a\x00b"},
        {"body": ""},
        {"body": " \n"},
        {"body": "a" * 4001},
        {"body": "a\x00b"},
    ],
)
async def test_emails_that_cannot_be_sent_are_refused(client, headers, session, bad):
    before = await state(session)
    response = await email(client, headers, **bad)
    assert response.status_code == 422
    assert await state(session) == before


@pytest.mark.parametrize("field", ["subject", "body"])
async def test_a_lone_surrogate_in_an_email_is_refused(client, headers, session, field):
    before = await state(session)
    fields = {"subject": '"Hello"', "body": '"Hi"', field: r'"a\ud800b"'}
    response = await client.post(
        f"/members/{MEMBER}/emails",
        content=f'{{"subject": {fields["subject"]}, "body": {fields["body"]}}}',
        headers={
            **headers,
            "Content-Type": "application/json",
            "Idempotency-Key": str(uuid4()),
        },
    )
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", field]
    assert await state(session) == before


# Idempotency and scopes


@pytest.mark.parametrize(
    ("call", "case"),
    [
        (place, {}),
        (release, {"held": True, "verified": True}),
        (verify, {}),
        (email, {}),
    ],
)
async def test_the_same_key_replays_the_first_answer(
    client, headers, add_case, session, call, case
):
    await add_case(**case)
    key = uuid4()
    first = await done(call(client, headers, key=key))
    after = await state(session)
    assert await done(call(client, headers, key=key)) == first
    assert await state(session) == after


@pytest.mark.parametrize(
    ("call", "scope"),
    [
        (place, "payments:write"),
        (release, "payments:write"),
        (verify, "payments:write"),
        (email, "comms:write"),
    ],
)
async def test_each_route_needs_its_scope(
    client, make_token, add_case, session, call, scope
):
    await add_case(held=call is release)
    before = await state(session)
    token = make_token([s for s in SCOPES if s != scope])
    response = await call(client, token)
    assert response.status_code == 403
    assert response.json() == {"detail": f"missing scope: {scope}"}
    assert await state(session) == before
