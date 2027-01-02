"""What the claim tests share: a claim of their own, and a look at its holds."""

from mock_enterprise.models import PaymentHold
from sqlalchemy import select

CLAIM = "C-700001"


async def holds_on(session, claim_id=CLAIM) -> list[PaymentHold]:
    rows = await session.scalars(
        select(PaymentHold)
        .where(PaymentHold.claim_id == claim_id)
        .order_by(PaymentHold.hold_id)
        .execution_options(populate_existing=True)
    )
    found = list(rows)
    await session.commit()
    return found
