"""Helpers shared by the smoke scripts: checks, logins and MCP calls."""

import argparse
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import NoReturn

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client
from mcp.types import CallToolResult, Tool

_ROOT = Path(__file__).resolve().parent.parent
_TOKEN_URL = "http://localhost:8080/realms/toolgate/protocol/openid-connect/token"


class Checks:
    def __init__(self) -> None:
        self._failures: list[str] = []

    def check(self, name: str, ok: bool, detail: str = "") -> None:
        print(f"[{'PASS' if ok else 'FAIL'}] {name}{' - ' + detail if detail else ''}")
        if not ok:
            self._failures.append(name)

    def finish(self) -> NoReturn:
        """Print the summary and exit: 1 if any check failed, else 0."""
        if self._failures:
            print(f"{len(self._failures)} check(s) failed")
            sys.exit(1)
        print("All checks passed")
        sys.exit(0)


def env_file_arg(argv: list[str] | None) -> Path:
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument(
        "--env-file",
        type=Path,
        default=_ROOT / ".env",
        metavar="PATH",
        help="env file holding the login secrets (default: .env in the stack root)",
    )
    return parser.parse_args(argv).env_file


def read_env_key(env_file: Path, key: str) -> str:
    """Value of ``key`` in ``env_file``. Errors name the key, never a value."""
    try:
        text = env_file.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        raise SystemExit(f"{env_file} not found (run scripts/gen_dev_env.py)") from None
    for line in text.splitlines():
        name, _, value = line.partition("=")
        if name == key:
            return value
    raise SystemExit(f"{key} missing from {env_file} (run scripts/gen_dev_env.py)")


async def client_token(env_file: Path, client_id: str, secret_key: str) -> str:
    """Access token of a client whose secret is ``secret_key`` in ``env_file``.

    Raises on a refused login.
    """
    data = {
        "grant_type": "client_credentials",
        "client_id": client_id,
        "client_secret": read_env_key(env_file, secret_key),
    }
    async with httpx.AsyncClient(timeout=10) as http:
        resp = await http.post(_TOKEN_URL, data=data)
    resp.raise_for_status()
    return resp.json()["access_token"]


async def dev_token(env_file: Path) -> str:
    """Access token of the dev-tester client. Raises on a refused login."""
    return await client_token(env_file, "dev-tester", "DEV_TESTER_CLIENT_SECRET")


async def is_running(url: str) -> bool:
    """Whether anything listens at ``url``. A server that fails still counts."""
    try:
        async with httpx.AsyncClient(timeout=10) as http:
            await http.post(url, json={})
    except (httpx.ConnectError, httpx.ConnectTimeout):
        return False
    except httpx.HTTPError:
        pass
    return True


@asynccontextmanager
async def _session(url: str, token: str):
    headers = {"Authorization": f"Bearer {token}"}
    async with (
        streamablehttp_client(url, headers=headers) as (r, w, _),
        ClientSession(r, w) as session,
    ):
        await session.initialize()
        yield session


async def call(url: str, token: str, tool: str, args: dict) -> CallToolResult:
    async with _session(url, token) as session:
        return await session.call_tool(tool, args)


async def list_tools(url: str, token: str) -> list[Tool]:
    async with _session(url, token) as session:
        return (await session.list_tools()).tools
