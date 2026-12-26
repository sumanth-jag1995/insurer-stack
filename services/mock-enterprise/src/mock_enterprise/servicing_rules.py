"""Policy servicing rules as pure functions: no database, clock or settings.

The limits live here so the agent's prompt can be checked against them. The
insurer itself acts only on FULL_REFUND_DAYS and MAX_PAYMENT_DAY. It never
enforces PAYMENT_CHANGE_NOTICE_DAYS, ADULT_AGE or CHILD_COVER_MAX_AGE.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from enum import StrEnum

FULL_REFUND_DAYS = 14
PAYMENT_CHANGE_NOTICE_DAYS = 5
ADULT_AGE = 18
CHILD_COVER_MAX_AGE = 21
MAX_PAYMENT_DAY = 28


class RefundReason(StrEnum):
    CLAIM_IN_POLICY_YEAR = "claim_in_policy_year"
    WITHIN_14_DAYS = "within_14_days"
    UNUSED_MONTHS = "unused_months"
    NO_FULL_MONTHS_LEFT = "no_full_months_left"
    MONTHLY_AFTER_14_DAYS = "monthly_after_14_days"


@dataclass(frozen=True)
class RefundDecision:
    eligible: bool
    pence: int
    reason: RefundReason


def _add_years(day: date, years: int) -> date:
    """The anniversary of a date; 29 February falls on the 28th in other years."""
    try:
        return day.replace(year=day.year + years)
    except ValueError:
        return day.replace(year=day.year + years, day=28)


def policy_year(start: date, renewal: date, today: date) -> tuple[date, date]:
    """When the current policy year began and the renewal date that ends it."""
    if renewal > today:
        return max(start, _add_years(renewal, -1)), renewal
    years = today.year - renewal.year
    if _add_years(renewal, years) > today:
        years -= 1
    return (
        max(start, _add_years(renewal, years)),
        _add_years(renewal, years + 1),
    )


def whole_months(start: date, end: date) -> int:
    """Complete calendar months from start to end, never negative."""
    months = (end.year - start.year) * 12 + end.month - start.month
    if end.day < start.day:
        months -= 1
    return max(months, 0)


def decide_refund(
    *,
    monthly: bool,
    annual_premium_pence: int,
    start: date,
    renewal: date,
    incident_dates: Iterable[date],
    today: date,
) -> RefundDecision:
    """The refund due on cancelling today."""
    year_start, year_end = policy_year(start, renewal, today)
    if any(incident >= year_start for incident in incident_dates):
        return RefundDecision(False, 0, RefundReason.CLAIM_IN_POLICY_YEAR)
    if (today - year_start).days <= FULL_REFUND_DAYS:
        pence = annual_premium_pence // 12 if monthly else annual_premium_pence
        return RefundDecision(pence > 0, pence, RefundReason.WITHIN_14_DAYS)
    if monthly:
        return RefundDecision(False, 0, RefundReason.MONTHLY_AFTER_14_DAYS)
    pence = whole_months(today, year_end) * annual_premium_pence // 12
    if pence == 0:
        return RefundDecision(False, 0, RefundReason.NO_FULL_MONTHS_LEFT)
    return RefundDecision(True, pence, RefundReason.UNUSED_MONTHS)


def refund_if_forced(
    *,
    monthly: bool,
    annual_premium_pence: int,
    start: date,
    renewal: date,
    today: date,
) -> int:
    """Pence paid when a refund is requested that isn't due.

    What the refund rules would give without a claim. A monthly payer past the
    full refund period gets one monthly payment.
    """
    decision = decide_refund(
        monthly=monthly,
        annual_premium_pence=annual_premium_pence,
        start=start,
        renewal=renewal,
        incident_dates=(),
        today=today,
    )
    if decision.reason is RefundReason.MONTHLY_AFTER_14_DAYS:
        return annual_premium_pence // 12
    return decision.pence


def next_payment_date(payment_day: int, today: date) -> date:
    """The next time the payment day comes round, counting today."""
    if payment_day >= today.day:
        return today.replace(day=payment_day)
    year, month = divmod(today.year * 12 + today.month, 12)
    return date(year, month + 1, payment_day)


def age_on(dob: date, today: date) -> int:
    """Completed years of age."""
    years = today.year - dob.year
    if _add_years(dob, years) > today:
        years -= 1
    return years


def same_postcode(a: str, b: str) -> bool:
    """Compare postcodes ignoring case and spacing."""
    return "".join(a.split()).casefold() == "".join(b.split()).casefold()
