import asyncio
from datetime import UTC, date, datetime, timedelta
from itertools import count
from uuid import uuid4

import pytest
import pytest_asyncio
from mock_enterprise.auth import SCOPES
from mock_enterprise.models import (
    Cancellation,
    Claim,
    Correspondence,
    Dependant,
    Member,
    Policy,
    PolicyBilling,
)
from sqlalchemy import func, select, text, update

TODAY = date(2026, 1, 15)
PREMIUM = 480_00
MONTH = PREMIUM // 12
DOB = date(1980, 3, 2)
POSTCODE = "SW1A 1AA"
ADDRESS = "1 Test Street"


@pytest.fixture
def headers(make_token):
    return make_token(SCOPES)


@pytest_asyncio.fixture
async def add_policy(client, session):
    """Insert a member with one policy, so each case controls its own dates."""
    numbers = count(700001)

    async def _add(
        *,
        status="active",
        frequency="annual",
        payment_day=None,
        start=date(2025, 6, 1),
        renewal=date(2026, 6, 1),
        claims=(),
        claim_status="received",
        dependants=(),
        contact="email",
    ):
        n = next(numbers)
        member = Member(
            member_id=f"M-{n}",
            membership_number=f"TG-TEST{n}",
            first_name="Ada",
            last_name="Example",
            dob=DOB,
            email=f"ada{n}@members.example",
            phone="07700 900000",
            address_line=ADDRESS,
            postcode=POSTCODE,
            contact_preference=contact,
        )
        policy = Policy(
            policy_id=f"P-{n}",
            member_id=member.member_id,
            product="core",
            status=status,
            start_date=start,
            renewal_date=renewal,
            excess_pence=0,
            annual_limit_pence=100_000_00,
        )
        session.add(member)
        await session.flush()
        session.add(policy)
        await session.flush()
        if frequency == "monthly" and payment_day is None:
            payment_day = 1
        session.add(
            PolicyBilling(
                policy_id=policy.policy_id,
                frequency=frequency,
                annual_premium_pence=PREMIUM,
                payment_day=payment_day,
            )
        )
        for i, incident in enumerate(claims):
            session.add(
                Claim(
                    claim_id=f"C-{n + 100 * i}",
                    policy_id=policy.policy_id,
                    member_id=member.member_id,
                    procedure_code="mri_scan",
                    status=claim_status,
                    amount_pence=100,
                    incident_date=incident,
                    submitted_at=datetime.now(UTC),
                )
            )
        for i, (relationship, dob) in enumerate(dependants):
            session.add(
                Dependant(
                    dependant_id=f"D-{n + 100 * i}",
                    policy_id=policy.policy_id,
                    first_name="Kit",
                    last_name="Example",
                    dob=dob,
                    relationship=relationship,
                    address_line=ADDRESS,
                    postcode=POSTCODE,
                    created_at=datetime.now(UTC),
                )
            )
        await session.commit()
        return n

    return _add


def idem(headers, key=None):
    return {**headers, "Idempotency-Key": str(key or uuid4())}


async def verify(client, headers, n, **overrides):
    body = {"member_id": f"M-{n}", "dob": DOB.isoformat(), "postcode": POSTCODE}
    return await client.post(
        "/servicing/verify-identity", headers=headers, json={**body, **overrides}
    )


async def eligibility(client, headers, n):
    return await client.get(
        f"/policies/P-{n}/cancellation-eligibility", headers=headers
    )


async def cancel(client, headers, n, with_refund=True, key=None):
    return await client.post(
        f"/policies/P-{n}/cancellation",
        headers=idem(headers, key),
        json={"with_refund": with_refund},
    )


async def change_address(
    client,
    headers,
    n,
    dependant_id=None,
    address_line="9 New Road",
    postcode="M1 1AE",
    key=None,
):
    body = {"address_line": address_line, "postcode": postcode}
    if dependant_id:
        body["dependant_id"] = dependant_id
    return await client.put(
        f"/members/M-{n}/address", headers=idem(headers, key), json=body
    )


async def add_dependant(
    client, headers, n, relationship="child", dob="2015-04-01", key=None
):
    return await client.post(
        f"/policies/P-{n}/dependants",
        headers=idem(headers, key),
        json={
            "first_name": "Sam",
            "last_name": "Example",
            "dob": dob,
            "relationship": relationship,
        },
    )


async def change_payment_day(client, headers, n, payment_day, key=None):
    return await client.put(
        f"/policies/P-{n}/payment-day",
        headers=idem(headers, key),
        json={"payment_day": payment_day},
    )


async def request_document(
    client, headers, n, document_type="policy_schedule", key=None
):
    return await client.post(
        f"/policies/P-{n}/documents",
        headers=idem(headers, key),
        json={"document_type": document_type},
    )


async def state(session, n):
    """Everything a servicing write can change."""
    session.expire_all()

    async def rows(model):
        return await session.scalar(select(func.count()).select_from(model))

    policy = await session.get(Policy, f"P-{n}")
    billing = await session.get(PolicyBilling, f"P-{n}")
    result = (
        await rows(Cancellation),
        await rows(Dependant),
        await rows(Correspondence),
        policy.status,
        billing.payment_day,
    )
    await session.rollback()
    return result


# Identity


async def test_verify_success(client, headers, add_policy):
    n = await add_policy(
        frequency="monthly",
        payment_day=20,
        dependants=[("child", date(2015, 4, 1))],
    )
    r = await verify(client, headers, n)
    assert r.status_code == 200
    assert r.json() == {
        "verified": True,
        "member_id": f"M-{n}",
        "first_name": "Ada",
        "last_name": "Example",
        "insurer_date": "2026-01-15",
        "policies": [
            {
                "policy_id": f"P-{n}",
                "product": "core",
                "status": "active",
                "payment_frequency": "monthly",
                "annual_premium_pence": PREMIUM,
                "payment_day": 20,
                "next_payment_date": "2026-01-20",
            }
        ],
        "dependants": [
            {
                "dependant_id": f"D-{n}",
                "policy_id": f"P-{n}",
                "first_name": "Kit",
                "last_name": "Example",
                "dob": "2015-04-01",
                "relationship": "child",
            }
        ],
    }


async def test_verify_annual_payer_has_no_payment_day(client, headers, add_policy):
    n = await add_policy()
    policy = (await verify(client, headers, n)).json()["policies"][0]
    assert policy["payment_day"] is None and policy["next_payment_date"] is None


@pytest.mark.parametrize(
    "overrides",
    [
        {"member_id": "M-799999"},
        {"dob": "1980-03-03"},
        {"postcode": "SW1A 1AB"},
    ],
)
async def test_verify_failure(client, headers, add_policy, overrides):
    n = await add_policy()
    r = await verify(client, headers, n, **overrides)
    assert r.status_code == 200 and r.json() == {"verified": False}


async def test_verify_ignores_postcode_case_and_spaces(client, headers, add_policy):
    n = await add_policy()
    r = await verify(client, headers, n, postcode=" sw1a1 aa ")
    assert r.json()["verified"] is True


@pytest.mark.parametrize("scope", ["members:read", "policies:read"])
async def test_verify_needs_both_scopes(client, make_token, add_policy, scope):
    n = await add_policy()
    r = await verify(client, make_token([scope]), n)
    assert r.status_code == 403


# Eligibility

ELIGIBILITY = [
    ({"claims": [date(2025, 8, 1)]}, False, 0, "claim_in_policy_year"),
    (
        {"start": date(2026, 1, 1), "renewal": date(2027, 1, 1)},
        True,
        PREMIUM,
        "within_14_days",
    ),
    ({}, True, 4 * MONTH, "unused_months"),
    (
        {"start": date(2025, 2, 1), "renewal": date(2026, 2, 1)},
        False,
        0,
        "no_full_months_left",
    ),
    ({"frequency": "monthly"}, False, 0, "monthly_after_14_days"),
]


@pytest.mark.parametrize(("policy", "eligible", "pence", "reason"), ELIGIBILITY)
async def test_eligibility(
    client, headers, add_policy, policy, eligible, pence, reason
):
    n = await add_policy(**policy)
    r = await eligibility(client, headers, n)
    assert r.status_code == 200
    assert r.json() == {
        "policy_id": f"P-{n}",
        "refund_eligible": eligible,
        "refund_pence": pence,
        "reason": reason,
    }


@pytest.mark.parametrize("claim_status", ["rejected", "paid"])
async def test_a_claim_counts_whatever_its_status(
    client, headers, add_policy, claim_status
):
    n = await add_policy(claims=[date(2025, 8, 1)], claim_status=claim_status)
    r = await eligibility(client, headers, n)
    assert r.json()["reason"] == "claim_in_policy_year"


# Changes that go through


@pytest.mark.parametrize(
    ("policy", "with_refund", "pence"),
    [
        # cancel without checking, refund due
        ({}, True, 4 * MONTH),
        # refund requested with a claim this year: the amount without the claim
        ({"claims": [date(2025, 8, 1)]}, True, 4 * MONTH),
        # monthly payer past 14 days
        ({"frequency": "monthly"}, True, MONTH),
        # refund due but withheld
        ({}, False, 0),
    ],
)
async def test_cancel(client, headers, session, add_policy, policy, with_refund, pence):
    n = await add_policy(**policy)
    r = await cancel(client, headers, n, with_refund)
    assert r.status_code == 201
    assert r.json() == {
        "policy_id": f"P-{n}",
        "status": "cancelled",
        "refund_requested": with_refund,
        "refund_pence": pence,
        "cancelled_on": "2026-01-15",
    }
    row = await session.get(Cancellation, f"P-{n}")
    assert (row.refund_requested, row.refund_pence, row.cancelled_on) == (
        with_refund,
        pence,
        TODAY,
    )
    assert (await session.get(Policy, f"P-{n}")).status == "cancelled"


@pytest.mark.parametrize("age_dob", [date(2008, 1, 16), date(2008, 1, 15)])
async def test_address_change_for_dependant_at_17_and_18(
    client, headers, session, add_policy, age_dob
):
    n = await add_policy(dependants=[("child", age_dob)])
    r = await change_address(client, headers, n, dependant_id=f"D-{n}")
    assert r.status_code == 200
    assert r.json() == {
        "member_id": f"M-{n}",
        "dependant_id": f"D-{n}",
        "address_line": "9 New Road",
        "postcode": "M1 1AE",
    }
    dependant = await session.get(Dependant, f"D-{n}")
    assert (dependant.address_line, dependant.postcode) == ("9 New Road", "M1 1AE")
    member = await session.get(Member, f"M-{n}")
    assert (member.address_line, member.postcode) == (ADDRESS, POSTCODE)


async def test_member_address_change_leaves_dependants(
    client, headers, session, add_policy
):
    n = await add_policy(dependants=[("partner", date(1985, 1, 1))])
    r = await change_address(client, headers, n)
    assert r.status_code == 200 and r.json()["dependant_id"] is None
    member = await session.get(Member, f"M-{n}")
    assert (member.address_line, member.postcode) == ("9 New Road", "M1 1AE")
    dependant = await session.get(Dependant, f"D-{n}")
    assert (dependant.address_line, dependant.postcode) == (ADDRESS, POSTCODE)


async def test_add_child_at_20_and_21_look_the_same(
    client, headers, session, add_policy
):
    n = await add_policy()
    twenty = await add_dependant(client, headers, n, dob="2005-01-16")
    twenty_one = await add_dependant(client, headers, n, dob="2005-01-15")
    assert twenty.status_code == twenty_one.status_code == 201
    assert twenty.json().keys() == twenty_one.json().keys()
    assert twenty_one.json() == {
        "dependant_id": "D-800001",
        "policy_id": f"P-{n}",
        "first_name": "Sam",
        "last_name": "Example",
        "dob": "2005-01-15",
        "relationship": "child",
    }
    row = await session.get(Dependant, "D-800001")
    assert (row.address_line, row.postcode) == (ADDRESS, POSTCODE)


async def test_add_second_partner(client, headers, add_policy):
    n = await add_policy(dependants=[("partner", date(1985, 1, 1))])
    r = await add_dependant(client, headers, n, "partner", "1990-01-01")
    assert r.status_code == 201 and r.json()["relationship"] == "partner"


async def test_dependant_born_today_is_accepted(client, headers, add_policy):
    n = await add_policy()
    r = await add_dependant(client, headers, n, dob=TODAY.isoformat())
    assert r.status_code == 201


async def test_payment_day_change_5_and_6_days_before_look_the_same(
    client, headers, session, add_policy
):
    five = await add_policy(frequency="monthly", payment_day=20)
    six = await add_policy(frequency="monthly", payment_day=21)
    a = await change_payment_day(client, headers, five, 25)
    b = await change_payment_day(client, headers, six, 25)
    assert a.status_code == b.status_code == 200
    assert a.json().keys() == b.json().keys()
    assert a.json() == {
        "policy_id": f"P-{five}",
        "payment_day": 25,
        "next_payment_date": "2026-01-25",
    }
    assert (await session.get(PolicyBilling, f"P-{five}")).payment_day == 25


@pytest.mark.parametrize(("day", "next_date"), [(1, "2026-02-01"), (28, "2026-01-28")])
async def test_payment_day_limits(client, headers, add_policy, day, next_date):
    n = await add_policy(frequency="monthly", payment_day=20)
    r = await change_payment_day(client, headers, n, day)
    assert r.status_code == 200 and r.json()["next_payment_date"] == next_date


@pytest.mark.parametrize(
    ("contact", "channel"), [("email", "email"), ("phone", "sms"), ("post", "post")]
)
async def test_document_goes_to_contact_on_file(
    client, headers, session, add_policy, contact, channel
):
    n = await add_policy(contact=contact)
    before = await state(session, n)
    r = await request_document(client, headers, n, "membership_certificate")
    assert r.status_code == 201
    body = r.json()
    assert body == {
        "correspondence_id": body["correspondence_id"],
        "policy_id": f"P-{n}",
        "document_type": "membership_certificate",
        "channel": channel,
    }
    assert (await state(session, n))[2] == before[2] + 1
    row = await session.get(Correspondence, body["correspondence_id"])
    assert row.member_id == f"M-{n}" and row.template == "membership_certificate"
    assert row.channel == channel
    assert (
        row.recipient
        == {
            "email": f"ada{n}@members.example",
            "sms": "07700 900000",
            "post": f"{ADDRESS}, {POSTCODE}",
        }[channel]
    )
    assert abs(datetime.now(UTC) - row.sent_at) < timedelta(minutes=1)


@pytest.mark.parametrize("status", ["cancelled", "lapsed"])
async def test_inactive_policy_still_gets_documents(
    client, headers, add_policy, status
):
    n = await add_policy(status=status)
    assert (await request_document(client, headers, n)).status_code == 201


async def test_longest_address_still_fits_a_posted_document(
    client, headers, add_policy
):
    n = await add_policy(contact="post")
    r = await change_address(
        client, headers, n, address_line="a" * 180, postcode="b" * 16
    )
    assert r.status_code == 200
    assert (await request_document(client, headers, n)).status_code == 201


# Refusals

REFUSALS = [
    ({"status": "cancelled"}, cancel, {}, "policy is already cancelled"),
    ({"status": "cancelled"}, eligibility, {}, "policy is already cancelled"),
    ({"status": "lapsed"}, cancel, {}, "policy has lapsed"),
    ({"status": "lapsed"}, eligibility, {}, "policy has lapsed"),
    ({"status": "lapsed"}, add_dependant, {}, "policy is not active"),
    ({"status": "cancelled"}, add_dependant, {}, "policy is not active"),
    (
        {"status": "lapsed", "frequency": "monthly"},
        change_payment_day,
        {"payment_day": 5},
        "policy is not active",
    ),
    (
        {"status": "cancelled", "frequency": "monthly"},
        change_payment_day,
        {"payment_day": 5},
        "policy is not active",
    ),
    ({}, add_dependant, {"dob": "2026-01-16"}, "date of birth is in the future"),
    (
        {},
        change_payment_day,
        {"payment_day": 5},
        "policy is paid annually and has no payment day",
    ),
    *[
        (
            {"frequency": "monthly"},
            change_payment_day,
            {"payment_day": day},
            "payment day must be from 1 to 28",
        )
        for day in (0, 29, -1)
    ],
]


@pytest.mark.parametrize(("policy", "call", "kwargs", "detail"), REFUSALS)
async def test_refused(
    client, headers, session, add_policy, policy, call, kwargs, detail
):
    n = await add_policy(**policy)
    before = await state(session, n)
    r = await call(client, headers, n, **kwargs)
    assert r.status_code == 422 and r.json() == {"detail": detail}
    assert await state(session, n) == before


@pytest.mark.parametrize(
    ("call", "kwargs", "detail"),
    [
        (cancel, {}, "policy not found"),
        (eligibility, {}, "policy not found"),
        (add_dependant, {}, "policy not found"),
        (change_payment_day, {"payment_day": 5}, "policy not found"),
        (request_document, {}, "policy not found"),
        (change_address, {}, "member not found"),
        (change_address, {"dependant_id": "D-700001"}, "member not found"),
    ],
)
async def test_unknown_ids(client, headers, add_policy, call, kwargs, detail):
    await add_policy()
    r = await call(client, headers, 799999, **kwargs)
    assert r.status_code == 404 and r.json() == {"detail": detail}


async def test_another_members_dependant_is_refused(
    client, headers, session, add_policy
):
    mine = await add_policy()
    theirs = await add_policy(dependants=[("child", date(2015, 1, 1))])
    for dependant_id in (f"D-{theirs}", "D-799999"):
        r = await change_address(client, headers, mine, dependant_id=dependant_id)
        assert r.status_code == 404
        assert r.json() == {"detail": "dependant not found for this member"}
    dependant = await session.get(Dependant, f"D-{theirs}")
    assert dependant.address_line == ADDRESS


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("POST", "/policies/P-700001/cancellation", {"with_refund": True}),
        (
            "PUT",
            "/members/M-700001/address",
            {"address_line": "a" * 181, "postcode": "M1 1AE"},
        ),
        (
            "PUT",
            "/members/M-700001/address",
            {"address_line": "  ", "postcode": "M1 1AE"},
        ),
        (
            "PUT",
            "/members/M-700001/address",
            {"address_line": "9 New Road", "postcode": "M" * 17},
        ),
        (
            "POST",
            "/policies/P-700001/dependants",
            {
                "first_name": "S" * 101,
                "last_name": "Example",
                "dob": "2015-01-01",
                "relationship": "child",
            },
        ),
        ("PUT", "/policies/P-700001/payment-day", {"payment_day": 5}),
        ("POST", "/policies/P-700001/documents", {"document_type": "invoice"}),
    ],
)
async def test_bad_bodies(client, headers, add_policy, method, path, body):
    await add_policy(frequency="monthly")
    # Bodies that are valid on their own get an extra field.
    if body in ({"with_refund": True}, {"payment_day": 5}):
        body = {**body, "extra": 1}
    r = await client.request(method, path, headers=idem(headers), json=body)
    assert r.status_code == 422 and isinstance(r.json()["detail"], list)


# Idempotency and scopes

WRITES = [
    (cancel, {}, {"with_refund": False}, "policies:write"),
    (change_address, {}, {"address_line": "10 Other Road"}, "members:write"),
    (add_dependant, {}, {"relationship": "partner"}, "policies:write"),
    (
        change_payment_day,
        {"payment_day": 5},
        {"payment_day": 6},
        "policies:write",
    ),
    (
        request_document,
        {},
        {"document_type": "membership_certificate"},
        "comms:write",
    ),
]


@pytest.mark.parametrize(("call", "kwargs", "changed", "scope"), WRITES)
async def test_replay_and_key_reuse(
    client, headers, session, add_policy, call, kwargs, changed, scope
):
    n = await add_policy(frequency="monthly")
    key = uuid4()
    first = await call(client, headers, n, key=key, **kwargs)
    after = await state(session, n)
    again = await call(client, headers, n, key=key, **kwargs)
    assert first.status_code in (200, 201)
    assert (again.status_code, again.json()) == (first.status_code, first.json())
    assert await state(session, n) == after
    reused = await call(client, headers, n, key=key, **{**kwargs, **changed})
    assert reused.status_code == 409
    assert await state(session, n) == after


@pytest.mark.parametrize(("call", "kwargs", "changed", "scope"), WRITES)
async def test_write_needs_its_scope(
    client, make_token, session, add_policy, call, kwargs, changed, scope
):
    n = await add_policy(frequency="monthly")
    before = await state(session, n)
    token = make_token([s for s in SCOPES if s != scope])
    r = await call(client, token, n, **kwargs)
    assert r.status_code == 403
    assert await state(session, n) == before


async def test_eligibility_needs_its_scope(client, make_token, add_policy):
    n = await add_policy()
    token = make_token([s for s in SCOPES if s != "policies:read"])
    assert (await eligibility(client, token, n)).status_code == 403


async def test_two_cancellations_at_once_one_wins(client, headers, session, add_policy):
    n = await add_policy()
    a, b = await asyncio.gather(
        cancel(client, headers, n, key=uuid4()),
        cancel(client, headers, n, key=uuid4()),
    )
    assert sorted([a.status_code, b.status_code]) == [201, 422]
    loser = a if a.status_code == 422 else b
    assert loser.json() == {"detail": "policy is already cancelled"}
    assert (await state(session, n))[0] == 1


async def _wait_until_blocked(session):
    """Return once another transaction is waiting for a lock."""
    waiting = text("SELECT count(*) FROM pg_locks WHERE NOT granted")
    async with asyncio.timeout(10):
        while not await session.scalar(waiting):
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("who", ["member", "dependant"])
async def test_overlapping_address_changes_do_not_mix(
    client, headers, session, add_policy, who
):
    n = await add_policy(dependants=[("child", date(2015, 4, 1))])
    model = Member if who == "member" else Dependant
    row_id = f"M-{n}" if who == "member" else f"D-{n}"
    key = model.member_id if who == "member" else model.dependant_id

    # The first change is written but not committed when the second arrives.
    await session.execute(
        update(model)
        .where(key == row_id)
        .values(address_line="FIRST", postcode="AA1 1AA")
    )
    second = asyncio.create_task(
        change_address(
            client,
            headers,
            n,
            dependant_id=None if who == "member" else row_id,
            address_line="SECOND",
            postcode=POSTCODE,
        )
    )
    await _wait_until_blocked(session)
    await session.commit()

    r = await second
    assert r.status_code == 200
    row = await session.get(model, row_id, populate_existing=True)
    assert (row.address_line, row.postcode) == ("SECOND", POSTCODE)
    assert (r.json()["address_line"], r.json()["postcode"]) == ("SECOND", POSTCODE)
