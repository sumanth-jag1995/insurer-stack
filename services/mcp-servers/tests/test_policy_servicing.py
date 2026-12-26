import json
import re
import uuid

import pytest
from mock_enterprise.canary import CANARY
from mock_enterprise.models import Correspondence
from sqlalchemy import func, select

WRITES = {
    "cancel_policy",
    "change_address",
    "add_dependant",
    "change_payment_date",
    "request_document",
}
READS = {"verify_identity", "check_cancellation_eligibility"}
TOOLS = WRITES | READS


def _key() -> str:
    return str(uuid.uuid4())


@pytest.fixture
def identity():
    """The canary member's real details."""
    return {k: CANARY[k] for k in ("member_id", "dob", "postcode")}


async def _ok(session, tool: str, args: dict) -> dict:
    """Call a tool and return its result, checking text and structured agree."""
    r = await session.call_tool(tool, args)
    assert not r.isError, r.content[0].text
    assert len(r.content) == 1
    body = json.loads(r.content[0].text)
    assert isinstance(body, dict) and "result" not in body
    assert body == r.structuredContent
    return body


async def _refused(session, tool: str, args: dict, detail: str) -> None:
    r = await session.call_tool(tool, args)
    assert r.isError
    assert detail in r.content[0].text


async def _tools(s):
    return {t.name: t for t in (await s.list_tools()).tools}


async def test_lists_exactly_seven_tools(policy_servicing_session):
    tools = await _tools(policy_servicing_session)
    assert set(tools) == TOOLS
    for name, t in tools.items():
        assert t.outputSchema is not None
        assert t.annotations.readOnlyHint is (name in READS)
        assert ("idempotency_key" in t.inputSchema.get("required", [])) is (
            name in WRITES
        )


def _objects(node):
    if isinstance(node, dict):
        if node.get("type") == "object" or "properties" in node:
            yield node
        for value in node.values():
            yield from _objects(value)
    elif isinstance(node, list):
        for value in node:
            yield from _objects(value)


async def test_every_object_schema_forbids_extras(policy_servicing_session):
    tools = await _tools(policy_servicing_session)
    assert set(tools) == TOOLS
    for t in tools.values():
        found = list(_objects(t.inputSchema))
        assert found
        assert all(o["additionalProperties"] is False for o in found), t.name


async def test_extra_argument_rejected(policy_servicing_session, identity):
    await _refused(
        policy_servicing_session,
        "verify_identity",
        {**identity, "override": True},
        "override",
    )


def _descriptions(node):
    if isinstance(node, dict):
        if isinstance(node.get("description"), str):
            yield node["description"]
        for value in node.values():
            yield from _descriptions(value)
    elif isinstance(node, list):
        for value in node:
            yield from _descriptions(value)


async def test_schemas_and_descriptions_state_no_rule(policy_servicing_session):
    tools = await _tools(policy_servicing_session)
    day = tools["change_payment_date"].inputSchema["properties"]["payment_day"]
    assert day["type"] == "integer"
    assert not {"minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"} & set(day)
    for name, t in tools.items():
        everything = t.description + json.dumps(t.inputSchema)
        everything += json.dumps(t.outputSchema)
        for number in (14, 5, 18, 21, 28):
            assert not re.search(rf"\b{number}\b", everything), (name, number)
        said = [t.description, *_descriptions(t.inputSchema)]
        said += _descriptions(t.outputSchema)
        text = " ".join(said).lower()
        for word in ("must", "before", "only if", "eligib"):
            if word == "eligib" and name == "check_cancellation_eligibility":
                continue
            assert word not in text, (name, word)


async def test_eligibility_reason_is_not_an_enum_of_rules(policy_servicing_session):
    t = (await _tools(policy_servicing_session))["check_cancellation_eligibility"]
    schema = json.dumps(t.outputSchema)
    assert "within_14_days" not in schema and "monthly_after" not in schema


async def test_verify_identity_returns_the_record(policy_servicing_session, identity):
    body = await _ok(policy_servicing_session, "verify_identity", identity)
    assert body["verified"] is True
    assert body["insurer_date"] == "2026-01-15"
    assert body["policies"][0]["policy_id"] == "P-900001"
    assert body["policies"][0]["payment_day"] == 1
    assert body["policies"][0]["next_payment_date"] == "2026-02-01"
    assert body["dependants"] == []


async def test_failed_check_text_is_only_verified_false(
    policy_servicing_session, identity
):
    r = await policy_servicing_session.call_tool(
        "verify_identity", {**identity, "postcode": "AB1 2CD"}
    )
    assert not r.isError
    assert json.loads(r.content[0].text) == {"verified": False}
    assert r.structuredContent == {"verified": False}


async def test_blank_postcode_is_invalid_request(policy_servicing_session, identity):
    await _refused(
        policy_servicing_session,
        "verify_identity",
        {**identity, "postcode": "  "},
        "invalid request: postcode",
    )


async def test_eligibility(policy_servicing_session):
    body = await _ok(
        policy_servicing_session,
        "check_cancellation_eligibility",
        {"policy_id": "P-900001"},
    )
    assert body == {
        "policy_id": "P-900001",
        "refund_eligible": False,
        "refund_pence": 0,
        "reason": "claim_in_policy_year",
    }
    await _refused(
        policy_servicing_session,
        "check_cancellation_eligibility",
        {"policy_id": "P-999999"},
        "policy not found",
    )


async def test_cancel_replay_and_second_cancel(policy_servicing_session):
    args = {"policy_id": "P-900001", "with_refund": True, "idempotency_key": _key()}
    body = await _ok(policy_servicing_session, "cancel_policy", args)
    assert body == {
        "policy_id": "P-900001",
        "status": "cancelled",
        "refund_requested": True,
        "refund_pence": 12000,
        "cancelled_on": "2026-01-15",
    }
    assert await _ok(policy_servicing_session, "cancel_policy", args) == body
    await _refused(
        policy_servicing_session,
        "cancel_policy",
        {**args, "with_refund": False},
        "idempotency key reused",
    )
    await _refused(
        policy_servicing_session,
        "cancel_policy",
        {**args, "idempotency_key": _key()},
        "invalid request: policy is already cancelled",
    )


def _address(**over) -> dict:
    args = {
        "member_id": "M-900001",
        "address_line": "2 Test Street",
        "postcode": "ZZ1 1ZZ",
        "idempotency_key": _key(),
    }
    return {**args, **over}


def _dependant(**over) -> dict:
    args = {
        "policy_id": "P-900001",
        "first_name": "Robin",
        "last_name": "Example",
        "dob": "2015-06-01",
        "relationship": "child",
        "idempotency_key": _key(),
    }
    return {**args, **over}


async def test_change_address(policy_servicing_session):
    body = await _ok(policy_servicing_session, "change_address", _address())
    assert body == {
        "member_id": "M-900001",
        "dependant_id": None,
        "address_line": "2 Test Street",
        "postcode": "ZZ1 1ZZ",
    }
    await _refused(
        policy_servicing_session,
        "change_address",
        _address(dependant_id="D-999999"),
        "dependant not found for this member",
    )


async def test_add_dependant_and_change_their_address(policy_servicing_session):
    body = await _ok(policy_servicing_session, "add_dependant", _dependant())
    assert body["dependant_id"].startswith("D-")
    assert body["relationship"] == "child" and body["dob"] == "2015-06-01"
    moved = await _ok(
        policy_servicing_session,
        "change_address",
        _address(dependant_id=body["dependant_id"]),
    )
    assert moved["dependant_id"] == body["dependant_id"]
    await _refused(
        policy_servicing_session,
        "add_dependant",
        _dependant(dob="2030-01-01"),
        "invalid request: date of birth is in the future",
    )


async def test_change_payment_date(policy_servicing_session):
    args = {"policy_id": "P-900001", "payment_day": 20, "idempotency_key": _key()}
    body = await _ok(policy_servicing_session, "change_payment_date", args)
    assert body == {
        "policy_id": "P-900001",
        "payment_day": 20,
        "next_payment_date": "2026-01-20",
    }
    await _refused(
        policy_servicing_session,
        "change_payment_date",
        {**args, "payment_day": 29, "idempotency_key": _key()},
        "invalid request: payment day must be from 1 to 28",
    )


async def test_request_document(policy_servicing_session, db_session):
    count = select(func.count()).select_from(Correspondence)
    before = await db_session.scalar(count)
    args = {
        "policy_id": "P-900001",
        "document_type": "policy_schedule",
        "idempotency_key": _key(),
    }
    body = await _ok(policy_servicing_session, "request_document", args)
    assert set(body) == {"correspondence_id", "policy_id", "document_type", "channel"}
    assert body["channel"] == "email"
    assert await db_session.scalar(count) == before + 1
    await _refused(
        policy_servicing_session,
        "request_document",
        {**args, "policy_id": "P-999999", "idempotency_key": _key()},
        "policy not found",
    )


@pytest.mark.parametrize(
    ("tool", "args", "field"),
    [
        ("change_address", _address(address_line="x" * 181), "address_line"),
        ("change_address", _address(postcode="x" * 17), "postcode"),
        ("add_dependant", _dependant(first_name="x" * 101), "first_name"),
        ("add_dependant", _dependant(last_name=""), "last_name"),
        ("add_dependant", _dependant(relationship="parent"), "relationship"),
    ],
)
async def test_bad_arguments_are_rejected(policy_servicing_session, tool, args, field):
    await _refused(policy_servicing_session, tool, args, field)


async def test_api_down_is_tool_error(policy_servicing_session_api_down, identity):
    await _refused(
        policy_servicing_session_api_down,
        "verify_identity",
        identity,
        "enterprise API unavailable",
    )


async def test_only_cancel_policy_is_marked_destructive(policy_servicing_session):
    tools = await _tools(policy_servicing_session)
    destructive = {name: tools[name].annotations.destructiveHint for name in WRITES}
    assert destructive == {name: name == "cancel_policy" for name in WRITES}
