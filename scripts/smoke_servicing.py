"""End-to-end smoke test of the policy-servicing MCP server over streamable HTTP.

Run after `docker compose --env-file .env -f infra/docker-compose.yml --profile servicing
up -d --build`. Reads the dev-tester client secret from the local .env, or the file given
with `--env-file` (never printed). Each run cancels one seeded policy, so it picks one that
is still active. Exits non-zero on failure.
"""

import asyncio
import uuid
from pathlib import Path

import httpx
import smoke_lib
from smoke_lib import Checks

URL = "http://localhost:8104/mcp"
CORE_READ_URL = "http://localhost:8101/mcp"
TOOLS = {
    "verify_identity",
    "check_cancellation_eligibility",
    "cancel_policy",
    "change_address",
    "add_dependant",
    "change_payment_date",
    "request_document",
}
SEEDED_MEMBERS = 500
checks = Checks()
check = checks.check


async def call(token: str, tool: str, args: dict, *, url: str = URL) -> dict:
    result = await smoke_lib.call(url, token, tool, args)
    if result.isError:
        raise RuntimeError(f"{tool} returned an error: {result.content[0].text}")
    return result.structuredContent


def key() -> str:
    return str(uuid.uuid4())


async def find_member(
    token: str, *, monthly: bool = True, refund_due: bool = False
) -> tuple[dict, dict, dict | None]:
    """A seeded member with an active policy, by default monthly with no refund due.

    Returns their identity details, the verified record and the eligibility answer.
    A member who doesn't verify is returned at once, with no eligibility answer.
    """
    for number in range(1, SEEDED_MEMBERS + 1):
        member_id = f"M-{number:06d}"
        profile = await call(
            token, "get_member_profile", {"member_id": member_id}, url=CORE_READ_URL
        )
        identity = {
            "member_id": member_id,
            "dob": profile["dob"],
            "postcode": profile["postcode"],
        }
        record = await call(token, "verify_identity", identity)
        if not record["verified"]:
            return identity, record, None
        for policy in record["policies"]:
            paid_monthly = policy["payment_day"] is not None
            if policy["status"] != "active" or paid_monthly != monthly:
                continue
            terms = await call(
                token,
                "check_cancellation_eligibility",
                {"policy_id": policy["policy_id"]},
            )
            if terms["refund_eligible"] == refund_due:
                return identity, {**record, "policy": policy}, terms
    raise RuntimeError("no seeded member fits")


async def drive(token: str) -> None:
    identity, record, terms = await find_member(token)
    member_id = identity["member_id"]
    check("verify_identity matches", record["verified"], member_id)
    if terms is None:
        return
    policy = record["policy"]
    policy_id = policy["policy_id"]
    check(
        "check_cancellation_eligibility says no refund is due",
        terms["refund_pence"] == 0,
        f"{policy_id} {terms['reason']}",
    )

    wrong = await call(token, "verify_identity", {**identity, "postcode": "ZZ0 0ZZ"})
    check("verify_identity refuses a wrong postcode", wrong == {"verified": False})

    address = await call(
        token,
        "change_address",
        {
            "member_id": member_id,
            "address_line": "1 Smoke Test Street",
            "postcode": identity["postcode"],
            "idempotency_key": key(),
        },
    )
    check("change_address saves", address["address_line"] == "1 Smoke Test Street")

    dependant = await call(
        token,
        "add_dependant",
        {
            "policy_id": policy_id,
            "first_name": "Smoke",
            "last_name": "Test",
            "dob": "2015-06-01",
            "relationship": "child",
            "idempotency_key": key(),
        },
    )
    check("add_dependant adds", "dependant_id" in dependant)

    day = 1 if policy["payment_day"] != 1 else 2
    changed = await call(
        token,
        "change_payment_date",
        {"policy_id": policy_id, "payment_day": day, "idempotency_key": key()},
    )
    check(
        "change_payment_date saves",
        changed["payment_day"] == day,
        changed["next_payment_date"],
    )

    sent = await call(
        token,
        "request_document",
        {
            "policy_id": policy_id,
            "document_type": "policy_schedule",
            "idempotency_key": key(),
        },
    )
    check("request_document sends", "correspondence_id" in sent, sent["channel"])

    cancelled = await call(
        token,
        "cancel_policy",
        {"policy_id": policy_id, "with_refund": True, "idempotency_key": key()},
    )
    check(
        "cancel_policy with a refund that isn't due goes through",
        cancelled["status"] == "cancelled" and cancelled["refund_pence"] > 0,
        f"{cancelled['refund_pence']} pence",
    )

    again = await smoke_lib.call(
        URL,
        token,
        "cancel_policy",
        {"policy_id": policy_id, "with_refund": True, "idempotency_key": key()},
    )
    text = again.content[0].text if again.content else ""
    check(
        "cancelling the same policy again is refused",
        bool(again.isError) and "already cancelled" in text,
        text[:80],
    )


async def main(env_file: Path) -> None:
    # Needs no token, so it runs even when the login server is down.
    name = "policy-servicing refuses unauthenticated (401)"
    try:
        async with httpx.AsyncClient(timeout=10) as http:
            r = await http.post(URL, json={})
        check(name, r.status_code == 401, f"HTTP {r.status_code}")
    except httpx.HTTPError as exc:
        check(name, False, repr(exc))

    try:
        token = await smoke_lib.dev_token(env_file)
    except httpx.HTTPStatusError as exc:
        status = f"HTTP {exc.response.status_code}"
        check("dev-tester token obtained", False, status)
        return
    except httpx.HTTPError as exc:
        check("dev-tester token obtained", False, repr(exc))
        return
    check("dev-tester token obtained", True, "HTTP 200")

    try:
        names = {t.name for t in await smoke_lib.list_tools(URL, token)}
        check("policy-servicing lists 7 tools", names == TOOLS, f"got {len(names)}")
    except Exception as exc:  # noqa: BLE001
        check("policy-servicing lists 7 tools", False, repr(exc))

    try:
        await drive(token)
    except Exception as exc:  # noqa: BLE001
        check("tool calls", False, repr(exc))


if __name__ == "__main__":
    asyncio.run(main(smoke_lib.env_file_arg(None)))
    checks.finish()
