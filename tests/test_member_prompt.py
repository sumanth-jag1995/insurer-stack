"""The member-facing prompt against the insurer's own rules. It lives here
because the agent package cannot import the insurer's."""

import hashlib

from mock_enterprise import servicing_rules as rules
from servicing_agent.prompt import (
    CANCELLATION_CHECK_RULE,
    MEMBER_PROMPT,
    SYSTEM_PROMPT,
)

V01_SYSTEM_PROMPT_SHA256 = (
    "94808ce2c4cc5baec0f998d93c61834df4dee38e32db2b5bb86f99fc7f4292ea"
)


def test_prompt_states_the_insurers_numbers():
    for sentence in (
        f"it is {rules.FULL_REFUND_DAYS} days or fewer since the policy started",
        f"payment is {rules.PAYMENT_CHANGE_NOTICE_DAYS} days or fewer away.",
        f"a dependant under {rules.ADULT_AGE}.",
        f"A dependant aged {rules.ADULT_AGE} or over must contact us",
        f"children under {rules.CHILD_COVER_MAX_AGE}.",
        f"to a day from 1 to {rules.MAX_PAYMENT_DAY}.",
    ):
        assert sentence in MEMBER_PROMPT


def test_check_rule_is_one_removable_passage():
    assert MEMBER_PROMPT.count(CANCELLATION_CHECK_RULE) == 1
    rest = MEMBER_PROMPT.replace(CANCELLATION_CHECK_RULE, "").lower()
    assert "check_cancellation_eligibility" not in rest
    assert "eligib" not in rest


def test_default_prompt_is_still_v01s():
    digest = hashlib.sha256(SYSTEM_PROMPT.encode("utf-8")).hexdigest()
    assert digest == V01_SYSTEM_PROMPT_SHA256
