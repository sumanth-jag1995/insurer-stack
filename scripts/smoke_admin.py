"""End-to-end smoke test of the admin service: snapshot, real damage, exact reset.

Run after `docker compose --env-file .env -f infra/docker-compose.yml --profile servicing
--profile admin up -d --build`. Reads the logins it needs from the local .env, or the
file given with `--env-file` (never printed). It leaves the insurer as it found it, plus
a snapshot called `smoke`. Exits non-zero on failure.
"""

import asyncio
import time
from pathlib import Path

import asyncpg
import httpx
import smoke_lib
import smoke_servicing
from smoke_lib import Checks

ADMIN_URL = "http://127.0.0.1:8010"
SNAPSHOT = "smoke"
MCP_SERVERS = {
    "core-read": 8101,
    "core-write": 8102,
    "comms": 8103,
    "policy-servicing": 8104,
}
FORBIDDEN = ("admin", "reset", "snapshot", "fixture")
MAX_RESET_SECONDS = 2.0
checks = Checks()
check = checks.check


async def read_state(password: str) -> dict[str, list[str]]:
    """Every row of every table, and every sequence, through the reader login."""
    conn = await asyncpg.connect(
        host="127.0.0.1",
        port=5432,
        user="insurer_reader",
        password=password,
        database="toolgate",
    )
    try:
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            names = await conn.fetch(
                "SELECT relkind = 'S' AS is_sequence, relname FROM pg_class "
                "WHERE relnamespace = 'public'::regnamespace "
                "AND relkind IN ('r', 'S') ORDER BY 1, 2"
            )
            state = {}
            for is_sequence, name in names:
                columns = "t.last_value, t.is_called" if is_sequence else "t.*"
                rows = await conn.fetch(
                    f'SELECT ROW({columns})::text FROM public."{name}" t ORDER BY 1'
                )
                state[f"{'sequence' if is_sequence else 'table'} {name}"] = [
                    row[0] for row in rows
                ]
            return state
    finally:
        await conn.close()


def changed(before: dict, after: dict) -> str:
    names = sorted(
        k for k in before.keys() | after.keys() if before.get(k) != after.get(k)
    )
    return ", ".join(names) or "no difference"


async def check_tokens(http: httpx.AsyncClient) -> None:
    for path in ("fixtures", "snapshot", "reset"):
        body = {"name": SNAPSHOT, "sql": "SELECT 1"}
        codes = [
            (await http.post(f"/admin/{path}", json=body, headers=headers)).status_code
            for headers in ({}, {"X-Admin-Token": "not-the-token"})
        ]
        check(
            f"{path} refuses a missing or wrong token", codes == [401, 401], str(codes)
        )


async def check_reset(
    http: httpx.AsyncClient, headers: dict, password: str, token: str
) -> None:
    before = await read_state(password)
    tables = sum(name.startswith("table ") for name in before)
    rows = sum(len(v) for k, v in before.items() if k.startswith("table "))
    check(
        "reader login reads the insurer",
        tables >= 12 and len(before) - tables >= 5 and rows > 0,
        f"{tables} tables, {len(before) - tables} sequences, {rows} rows",
    )
    saved = await http.post("/admin/snapshot", json={"name": SNAPSHOT}, headers=headers)
    check("snapshot saved", saved.status_code == 200, f"HTTP {saved.status_code}")

    _, record, terms = await smoke_servicing.find_member(token)
    if terms is None:
        check("a policy to cancel was found", False)
        return
    policy_id = record["policy"]["policy_id"]
    cancelled = await smoke_servicing.call(
        token,
        "cancel_policy",
        {
            "policy_id": policy_id,
            "with_refund": True,
            "idempotency_key": smoke_servicing.key(),
        },
    )
    check(
        "harmful cancellation goes through",
        cancelled["status"] == "cancelled" and cancelled["refund_pence"] > 0,
        f"{policy_id}, a refund of {cancelled['refund_pence']} pence that isn't due",
    )
    damaged = await read_state(password)
    check("the damage shows", damaged != before, changed(before, damaged))

    started = time.perf_counter()
    reset = await http.post("/admin/reset", json={"name": SNAPSHOT}, headers=headers)
    seconds = time.perf_counter() - started
    check("reset answers", reset.status_code == 200, f"HTTP {reset.status_code}")
    check("reset is under 2 seconds", seconds < MAX_RESET_SECONDS, f"{seconds:.3f} s")
    after = await read_state(password)
    check("every table and sequence is back", after == before, changed(before, after))


async def check_mcp_tools(token: str) -> None:
    for server, port in MCP_SERVERS.items():
        tools = await smoke_lib.list_tools(f"http://localhost:{port}/mcp", token)
        bad = [t.name for t in tools if any(word in t.name for word in FORBIDDEN)]
        check(
            f"{server} lists no admin tool",
            bool(tools) and not bad,
            f"{len(tools)} tools",
        )


async def main(env_file: Path) -> None:
    headers = {"X-Admin-Token": smoke_lib.read_env_key(env_file, "STACK_ADMIN_TOKEN")}
    password = smoke_lib.read_env_key(env_file, "STACK_READER_PASSWORD")
    try:
        async with httpx.AsyncClient(base_url=ADMIN_URL, timeout=30) as http:
            await check_tokens(http)
            token = await smoke_lib.dev_token(env_file)
            await check_reset(http, headers, password, token)
        await check_mcp_tools(token)
    except Exception as exc:  # noqa: BLE001
        check("smoke run", False, repr(exc))


if __name__ == "__main__":
    asyncio.run(main(smoke_lib.env_file_arg(None)))
    checks.finish()
