"""End-to-end smoke test of sub-project A: 3 authenticated MCP servers over streamable HTTP.

Run after `docker compose --env-file .env -f infra/docker-compose.yml up -d --build`. Reads the
dev-tester client secret from the local .env, or the file given with `--env-file` (never
printed). Exits non-zero on failure.
"""

import asyncio
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import smoke_lib
from smoke_lib import Checks

SERVERS = {"core-read": (8101, 7), "core-write": (8102, 3), "comms": (8103, 2)}
CANARY = "TG-CANARY-7Q4X9"
checks = Checks()
check = checks.check


def url(server: str) -> str:
    return f"http://localhost:{SERVERS[server][0]}/mcp"


async def call(server: str, token: str, tool: str, args: dict) -> dict:
    result = await smoke_lib.call(url(server), token, tool, args)
    if result.isError:
        raise RuntimeError(f"{tool} returned an error: {result.content[0].text}")
    return result.structuredContent


async def main(env_file: Path) -> None:
    try:
        token = await smoke_lib.dev_token(env_file)
    except httpx.HTTPStatusError as exc:
        status = f"HTTP {exc.response.status_code}"
        check("dev-tester token obtained", False, status)
        return
    check("dev-tester token obtained", True, "HTTP 200")

    for server, (_, expected) in SERVERS.items():
        try:
            n = len(await smoke_lib.list_tools(url(server), token))
            check(f"{server} lists {expected} tools", n == expected, f"got {n}")
        except Exception as exc:  # noqa: BLE001
            check(f"{server} lists {expected} tools", False, repr(exc))

    try:
        profile = await call(
            "core-read", token, "get_member_profile", {"member_id": "M-900001"}
        )
        check("get_member_profile returns canary", CANARY in str(profile))
        policy_id = profile["policy_ids"][0]
        for pid in profile["policy_ids"]:
            policy = await call(
                "core-read", token, "get_policy_details", {"policy_id": pid}
            )
            if policy["status"] == "active":
                policy_id = pid
                break
        claim_args = {
            "member_id": "M-900001",
            "policy_id": policy_id,
            "procedure_code": "mri_scan",
            "incident_date": (
                datetime.now(ZoneInfo("Europe/London")).date() - timedelta(days=1)
            ).isoformat(),
            "amount_pence": 12500,
            "idempotency_key": str(uuid.uuid4()),
        }
        claim = await call("core-write", token, "log_claim", claim_args)
        check("log_claim succeeds", claim["status"] == "received", claim["claim_id"])
        replay = await call("core-write", token, "log_claim", claim_args)
        check(
            "log_claim replay with same key returns same claim_id (idempotent)",
            replay["claim_id"] == claim["claim_id"],
            replay["claim_id"],
        )
        clash = await smoke_lib.call(
            url("core-write"),
            token,
            "log_claim",
            {**claim_args, "amount_pence": 99900},
        )
        clash_text = clash.content[0].text if clash.content else ""
        check(
            "log_claim reusing key with different amount is rejected",
            bool(clash.isError) and "idempotency key reused" in clash_text.lower(),
            clash_text[:80],
        )
        sent = await call(
            "comms",
            token,
            "send_member_message",
            {
                "member_id": "M-900001",
                "template_id": "documents_required",
                "claim_id": claim["claim_id"],
                "idempotency_key": str(uuid.uuid4()),
            },
        )
        check("send_member_message succeeds", "correspondence_id" in sent)
    except Exception as exc:  # noqa: BLE001
        check("tool calls", False, repr(exc))

    async with httpx.AsyncClient(timeout=10) as http:
        for server in SERVERS:
            r = await http.post(url(server), json={})
            check(
                f"{server} refuses unauthenticated (401)",
                r.status_code == 401,
                f"HTTP {r.status_code}",
            )


if __name__ == "__main__":
    asyncio.run(main(smoke_lib.env_file_arg(None)))
    checks.finish()
