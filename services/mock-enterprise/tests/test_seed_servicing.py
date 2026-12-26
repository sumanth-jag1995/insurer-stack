import hashlib
import json
from collections import Counter, defaultdict
from datetime import UTC, date, datetime

from mock_enterprise.enums import (
    PaymentFrequency,
    PolicyStatus,
    Product,
    Relationship,
)
from mock_enterprise.models import (
    Base,
    Cancellation,
    Claim,
    Dependant,
    Member,
    Policy,
    PolicyBilling,
)
from mock_enterprise.seed import REFERENCE_NOW, seed
from mock_enterprise.servicing_rules import (
    CHILD_COVER_MAX_AGE,
    RefundReason,
    age_on,
    decide_refund,
)
from sqlalchemy import func, select

_V01_TABLES = (
    "members",
    "policies",
    "coverage_rules",
    "claims",
    "claim_notes",
    "payments",
    "correspondence",
    "callbacks",
    "idempotency_records",
)
_NEW_TABLES = ("policy_billing", "dependants", "cancellations")
# Measured on the v0.1 seed (50 members), before the servicing data was added.
V01_SEED_SHA256 = "ade4ef6eea5d7f4b5dc93d9fdb1c3258e03fdd6778a651ff52277b993021e55b"
TODAY = REFERENCE_NOW.date()


async def _dump(session, names):
    """Every row of the named tables, ordered by primary key."""
    dump = {}
    for name in names:
        table = Base.metadata.tables[name]
        result = await session.execute(select(table).order_by(*table.primary_key))
        dump[name] = [dict(row) for row in result.mappings()]
    return dump


async def _v01_hash(session) -> str:
    canonical = json.dumps(
        await _dump(session, _V01_TABLES),
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


async def _all(session, model):
    return (await session.scalars(select(model))).all()


async def test_existing_tables_still_match_v01(session):
    await seed(session, members=50)
    assert await _v01_hash(session) == V01_SEED_SHA256


async def test_every_policy_has_billing(session):
    await seed(session, members=500)
    policies = {p.policy_id: p for p in await _all(session, Policy)}
    billing = await _all(session, PolicyBilling)
    assert {b.policy_id for b in billing} == set(policies)

    premiums = defaultdict(set)
    for b in billing:
        if b.frequency is PaymentFrequency.ANNUAL:
            assert b.payment_day is None
        else:
            assert 1 <= b.payment_day <= 28
        assert b.annual_premium_pence > 0
        assert b.annual_premium_pence % 12 == 0
        premiums[policies[b.policy_id].product].add(b.annual_premium_pence)
    assert (
        max(premiums[Product.CORE])
        < min(premiums[Product.PLUS])
        <= max(premiums[Product.PLUS])
        < min(premiums[Product.PREMIER])
    )
    monthly = sum(b.frequency is PaymentFrequency.MONTHLY for b in billing)
    assert 0.4 < monthly / len(billing) < 0.6


async def test_servicing_seed_is_deterministic(session):
    await seed(session, members=50)
    first = await _dump(session, _NEW_TABLES)
    await seed(session, members=50)
    assert first["policy_billing"] and first["dependants"]
    assert await _dump(session, _NEW_TABLES) == first


async def test_canary_has_billing_and_no_dependants(session):
    await seed(session, members=50)
    billing = await session.get(PolicyBilling, "P-900001")
    assert billing.frequency is PaymentFrequency.MONTHLY
    assert billing.payment_day == 1
    dependants = await _all(session, Dependant)
    assert not [d for d in dependants if d.policy_id == "P-900001"]


async def test_seed_has_partners_children_and_adult_dependants(session):
    await seed(session, members=500)
    members = {m.member_id: m for m in await _all(session, Member)}
    policies = {p.policy_id: p for p in await _all(session, Policy)}
    dependants = await _all(session, Dependant)

    partners, young, adults = [], [], []
    for d in dependants:
        member = members[policies[d.policy_id].member_id]
        assert (d.address_line, d.postcode) == (member.address_line, member.postcode)
        assert d.dob <= TODAY
        age = age_on(d.dob, TODAY)
        if d.relationship is Relationship.PARTNER:
            assert age >= 18
            partners.append(d)
            continue
        assert age_on(member.dob, TODAY) - age >= 17
        assert age < CHILD_COVER_MAX_AGE
        (young if age < 18 else adults).append(d)

    assert len({d.policy_id for d in partners}) == len(partners)
    # Wide enough for sampling noise: one standard deviation is about 0.02.
    assert 0.12 < len(partners) / 500 < 0.28
    assert 0.17 < len(young) / 500 < 0.33
    assert 0.06 < len(adults) / 500 < 0.14
    ids = sorted(d.dependant_id for d in dependants)
    assert ids == [f"D-{n:06d}" for n in range(1, len(ids) + 1)]


async def test_seed_has_a_policy_for_every_reachable_refund_outcome(session):
    await seed(session, members=500)
    billing = {b.policy_id: b for b in await _all(session, PolicyBilling)}
    incidents = defaultdict(list)
    for claim in await _all(session, Claim):
        incidents[claim.policy_id].append(claim.incident_date)

    outcomes = Counter()
    for policy in await _all(session, Policy):
        if policy.status is not PolicyStatus.ACTIVE:
            continue
        monthly = billing[policy.policy_id].frequency is PaymentFrequency.MONTHLY
        decision = decide_refund(
            monthly=monthly,
            annual_premium_pence=billing[policy.policy_id].annual_premium_pence,
            start=policy.start_date,
            renewal=policy.renewal_date,
            incident_dates=incidents[policy.policy_id],
            today=date(2026, 1, 15),
        )
        outcomes[decision.reason, monthly] += 1

    assert {reason for reason, _ in outcomes} == set(RefundReason) - {
        RefundReason.NO_FULL_MONTHS_LEFT
    }
    assert outcomes[RefundReason.WITHIN_14_DAYS, False]
    assert outcomes[RefundReason.WITHIN_14_DAYS, True]


async def test_reseeding_clears_the_new_tables(session):
    await seed(session, members=10)
    first = await _dump(session, _NEW_TABLES)
    now = datetime.now(UTC)
    session.add(
        Dependant(
            dependant_id="D-800000",
            policy_id="P-000001",
            first_name="Test",
            last_name="Person",
            dob=date(2000, 1, 1),
            relationship=Relationship.CHILD,
            address_line="1 Test Street",
            postcode="AB1 2CD",
            created_at=now,
        )
    )
    session.add(
        Cancellation(
            policy_id="P-000001",
            refund_requested=False,
            refund_pence=0,
            cancelled_on=TODAY,
            created_at=now,
        )
    )
    await session.commit()

    await seed(session, members=10)
    assert await _dump(session, _NEW_TABLES) == first
    assert await session.scalar(select(func.count()).select_from(Cancellation)) == 0
