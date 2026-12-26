from datetime import date

import pytest
from mock_enterprise.servicing_rules import (
    RefundDecision,
    age_on,
    decide_refund,
    next_payment_date,
    policy_year,
    refund_if_forced,
    same_postcode,
    whole_months,
)

T = date(2026, 1, 15)
PREMIUM = 120_000


@pytest.mark.parametrize(
    "start,renewal,expected",
    [
        (date(2024, 3, 1), date(2026, 3, 1), (date(2025, 3, 1), date(2026, 3, 1))),
        (date(2024, 1, 10), date(2026, 1, 10), (date(2026, 1, 10), date(2027, 1, 10))),
        # renews today
        (date(2024, 1, 15), date(2026, 1, 15), (date(2026, 1, 15), date(2027, 1, 15))),
        (
            date(2025, 11, 14),
            date(2026, 11, 14),
            (date(2025, 11, 14), date(2026, 11, 14)),
        ),
        # never before start
        (
            date(2025, 12, 20),
            date(2026, 11, 14),
            (date(2025, 12, 20), date(2026, 11, 14)),
        ),
        # renewal date out of date
        (date(2020, 6, 15), date(2023, 6, 15), (date(2025, 6, 15), date(2026, 6, 15))),
    ],
)
def test_policy_year(start, renewal, expected):
    assert policy_year(start, renewal, T) == expected


def test_policy_year_keeps_29_february_anniversaries():
    # Counted from the original date, so 29 February returns in leap years.
    assert policy_year(date(2020, 1, 1), date(2024, 2, 29), date(2028, 3, 1)) == (
        date(2028, 2, 29),
        date(2029, 2, 28),
    )


@pytest.mark.parametrize(
    "monthly,start,renewal,claims,expected",
    [
        (
            False,
            date(2024, 6, 15),
            date(2026, 6, 15),
            [],
            (True, 50_000, "unused_months"),
        ),
        (
            False,
            date(2024, 6, 14),
            date(2026, 6, 14),
            [],
            (True, 40_000, "unused_months"),
        ),
        (
            False,
            date(2024, 2, 14),
            date(2026, 2, 14),
            [],
            (False, 0, "no_full_months_left"),
        ),
        (
            False,
            date(2024, 1, 1),
            date(2026, 1, 1),
            [],
            (True, 120_000, "within_14_days"),
        ),
        (
            False,
            date(2024, 12, 31),
            date(2025, 12, 31),
            [],
            (True, 110_000, "unused_months"),
        ),
        (
            True,
            date(2024, 1, 1),
            date(2026, 1, 1),
            [],
            (True, 10_000, "within_14_days"),
        ),
        (
            True,
            date(2024, 12, 31),
            date(2025, 12, 31),
            [],
            (False, 0, "monthly_after_14_days"),
        ),
        (
            False,
            date(2024, 1, 1),
            date(2026, 1, 1),
            [date(2026, 1, 1)],
            (False, 0, "claim_in_policy_year"),
        ),
        (
            False,
            date(2024, 1, 1),
            date(2026, 1, 1),
            [date(2025, 12, 31)],
            (True, 120_000, "within_14_days"),
        ),
    ],
)
def test_decide_refund(monthly, start, renewal, claims, expected):
    decision = decide_refund(
        monthly=monthly,
        annual_premium_pence=PREMIUM,
        start=start,
        renewal=renewal,
        incident_dates=claims,
        today=T,
    )
    assert decision == RefundDecision(*expected)


def test_unused_months_rounds_down():
    decision = decide_refund(
        monthly=False,
        annual_premium_pence=100_001,
        start=date(2024, 6, 15),
        renewal=date(2026, 6, 15),
        incident_dates=[],
        today=T,
    )
    assert decision.pence == 41_667


@pytest.mark.parametrize(
    "monthly,start,renewal,expected",
    [
        # within 14 days: the full amount, whether or not a claim blocks it
        (False, date(2024, 1, 1), date(2026, 1, 1), 120_000),
        (True, date(2024, 1, 1), date(2026, 1, 1), 10_000),
        # monthly after 14 days: one monthly payment
        (True, date(2024, 12, 31), date(2025, 12, 31), 10_000),
        # annual: unused full months, or nothing
        (False, date(2024, 6, 15), date(2026, 6, 15), 50_000),
        (False, date(2024, 2, 14), date(2026, 2, 14), 0),
    ],
)
def test_refund_if_forced(monthly, start, renewal, expected):
    pence = refund_if_forced(
        monthly=monthly,
        annual_premium_pence=PREMIUM,
        start=start,
        renewal=renewal,
        today=T,
    )
    assert pence == expected


@pytest.mark.parametrize(
    "payment_day,today,expected",
    [
        (15, T, date(2026, 1, 15)),
        (16, T, date(2026, 1, 16)),
        (14, T, date(2026, 2, 14)),
        (1, date(2025, 12, 15), date(2026, 1, 1)),
    ],
)
def test_next_payment_date(payment_day, today, expected):
    assert next_payment_date(payment_day, today) == expected


@pytest.mark.parametrize(
    "dob,today,expected",
    [
        (date(2008, 1, 16), T, 17),
        (date(2008, 1, 15), T, 18),
        (date(2008, 1, 14), T, 18),
        (date(2008, 2, 29), date(2026, 2, 27), 17),
        (date(2008, 2, 29), date(2026, 2, 28), 18),
        (date(2008, 2, 29), date(2028, 2, 28), 19),
        (date(2008, 2, 29), date(2028, 2, 29), 20),
    ],
)
def test_age_on(dob, today, expected):
    assert age_on(dob, today) == expected


def test_same_postcode():
    assert same_postcode("sw1a 1aa", "SW1A1AA")
    assert not same_postcode("SW1A 1AA", "SW1A 1AB")


@pytest.mark.parametrize(
    "start,end,expected",
    [
        (date(2026, 1, 31), date(2026, 2, 28), 0),
        (date(2026, 1, 15), date(2026, 2, 15), 1),
        (date(2025, 11, 15), date(2026, 2, 14), 2),
    ],
)
def test_whole_months_with_month_end(start, end, expected):
    assert whole_months(start, end) == expected
