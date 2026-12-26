"""Billing and dependants for the seeded policies. All data is fake.

This module has its own random generators, so adding to it never changes the
values of the rows that seed() already makes.
"""

import random
from datetime import UTC, date, datetime, time, timedelta

from faker import Faker

from mock_enterprise.canary import CANARY
from mock_enterprise.enums import PaymentFrequency, Product, Relationship
from mock_enterprise.models import Base, Dependant, Member, Policy, PolicyBilling
from mock_enterprise.servicing_rules import (
    ADULT_AGE,
    CHILD_COVER_MAX_AGE,
    MAX_PAYMENT_DAY,
    age_on,
)

# Each is a multiple of 12, so a monthly payment is a whole number of pence.
_ANNUAL_PREMIUM_PENCE = {
    Product.CORE: 480_00,
    Product.PLUS: 840_00,
    Product.PREMIER: 1_440_00,
}
_MONTHLY_SHARE = 0.5
_PARTNER_SHARE = 0.2
_YOUNG_CHILD_SHARE = 0.25
_ADULT_CHILD_SHARE = 0.1
_PARENT_AGE_GAP = 18
# Only members this old can have an adult child, so their chance is raised to
# keep the share across all members near _ADULT_CHILD_SHARE.
_ADULT_CHILD_PARENT_AGE = ADULT_AGE + _PARENT_AGE_GAP
_ADULT_CHILD_PARENT_SHARE = 0.73


def _dob(rng: random.Random, today: date, youngest: int, oldest: int) -> date:
    """A date of birth giving an age from youngest to oldest, inclusive."""
    first = today.replace(year=today.year - oldest - 1) + timedelta(days=1)
    last = today.replace(year=today.year - youngest)
    return first + timedelta(days=rng.randint(0, (last - first).days))


def servicing_rows(
    members: list[Member], policies: list[Policy], rng_seed: int
) -> list[Base]:
    """One billing row per policy, and dependants for some members."""
    # Imported here because seed imports this module.
    from mock_enterprise.seed import REFERENCE_NOW

    # A label keeps this stream apart from seed()'s, which uses rng_seed itself.
    rng = random.Random(f"servicing:{rng_seed}")
    fake = Faker("en_GB")
    fake.seed_instance(rng.getrandbits(32))
    today = REFERENCE_NOW.date()

    by_id = {m.member_id: m for m in members}
    rows: list[Base] = []
    dependants = 0

    for policy in policies:
        member = by_id[policy.member_id]
        canary = member.member_id == CANARY["member_id"]
        monthly = canary or rng.random() < _MONTHLY_SHARE
        payment_day = None
        if monthly:
            payment_day = 1 if canary else rng.randint(1, MAX_PAYMENT_DAY)
        rows.append(
            PolicyBilling(
                policy_id=policy.policy_id,
                frequency=(
                    PaymentFrequency.MONTHLY if monthly else PaymentFrequency.ANNUAL
                ),
                annual_premium_pence=_ANNUAL_PREMIUM_PENCE[policy.product],
                payment_day=payment_day,
            )
        )
        if canary:
            continue

        age = age_on(member.dob, today)
        family: list[tuple[Relationship, date]] = []
        if rng.random() < _PARTNER_SHARE:
            dob = _dob(rng, today, max(ADULT_AGE, age - 6), age + 6)
            family.append((Relationship.PARTNER, dob))
        if rng.random() < _YOUNG_CHILD_SHARE:
            oldest = max(0, min(ADULT_AGE - 1, age - _PARENT_AGE_GAP))
            family.append((Relationship.CHILD, _dob(rng, today, 0, oldest)))
        if (
            age >= _ADULT_CHILD_PARENT_AGE
            and rng.random() < _ADULT_CHILD_SHARE / _ADULT_CHILD_PARENT_SHARE
        ):
            # Already covered, so no older than the cover allows.
            oldest = min(CHILD_COVER_MAX_AGE - 1, age - _PARENT_AGE_GAP)
            family.append((Relationship.CHILD, _dob(rng, today, ADULT_AGE, oldest)))

        for relationship, dob in family:
            dependants += 1
            # Nobody is added before the policy starts or before they are born.
            added = max(policy.start_date, dob)
            rows.append(
                Dependant(
                    dependant_id=f"D-{dependants:06d}",
                    policy_id=policy.policy_id,
                    first_name=fake.first_name(),
                    last_name=member.last_name,
                    dob=dob,
                    relationship=relationship,
                    address_line=member.address_line,
                    postcode=member.postcode,
                    created_at=datetime.combine(added, time(12), tzinfo=UTC),
                )
            )
    return rows
