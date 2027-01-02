import importlib
from functools import partial
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest
from mock_enterprise.documents import extract_pdf

from scripts import smoke_lib
from scripts.smoke_lib import Checks, env_file_arg, read_env_key

ROOT = Path(__file__).resolve().parent.parent
_ASYNC_CLIENT = httpx.AsyncClient


def test_env_file_arg_defaults_to_repo_env_and_accepts_a_path(tmp_path):
    assert env_file_arg([]) == ROOT / ".env"
    other = tmp_path / "project.env"
    assert env_file_arg(["--env-file", str(other)]) == other


def test_read_env_key_names_the_key_and_never_a_value(tmp_path):
    env = tmp_path / ".env"
    env.write_bytes(b"\xef\xbb\xbfFIRST=dummy-one\nOTHER=dummy=two\n")
    assert read_env_key(env, "FIRST") == "dummy-one"
    assert read_env_key(env, "OTHER") == "dummy=two"
    with pytest.raises(SystemExit) as err:
        read_env_key(env, "ABSENT")
    assert "ABSENT" in str(err.value)
    assert "dummy" not in str(err.value)


def test_read_env_key_missing_file_exits_with_a_message(tmp_path):
    with pytest.raises(SystemExit) as err:
        read_env_key(tmp_path / "nope.env", "ABSENT")
    assert "nope.env" in str(err.value)


@pytest.mark.parametrize(("ok", "code"), [(True, 0), (False, 1)])
def test_checks_finish_exit_code_reflects_failures(capsys, ok, code):
    checks = Checks()
    checks.check("first", ok, "detail")
    checks.check("second", True)
    with pytest.raises(SystemExit) as err:
        checks.finish()
    assert err.value.code == code
    assert f"[{'PASS' if ok else 'FAIL'}] first - detail" in capsys.readouterr().out


def _answer_with(monkeypatch, handler):
    client = partial(_ASYNC_CLIENT, transport=httpx.MockTransport(handler))
    monkeypatch.setattr(smoke_lib.httpx, "AsyncClient", client)


async def test_client_token_logs_in_as_the_named_client(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("PORTAL=dummy-portal\nDEV_TESTER_CLIENT_SECRET=dummy-dev\n")
    sent = []

    def handler(request):
        sent.append({k: v[0] for k, v in parse_qs(request.content.decode()).items()})
        return httpx.Response(200, json={"access_token": f"token-{len(sent)}"})

    _answer_with(monkeypatch, handler)
    assert await smoke_lib.client_token(env, "portal", "PORTAL") == "token-1"
    assert await smoke_lib.dev_token(env) == "token-2"
    grant = {"grant_type": "client_credentials"}
    assert sent == [
        {**grant, "client_id": "portal", "client_secret": "dummy-portal"},
        {**grant, "client_id": "dev-tester", "client_secret": "dummy-dev"},
    ]


async def test_client_token_raises_on_a_refused_login(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("PORTAL=dummy-portal\n")
    _answer_with(monkeypatch, lambda request: httpx.Response(401))
    with pytest.raises(httpx.HTTPStatusError):
        await smoke_lib.client_token(env, "portal", "PORTAL")


async def test_is_running_is_false_only_when_nothing_listens(monkeypatch):
    _answer_with(monkeypatch, lambda request: httpx.Response(401))
    assert await smoke_lib.is_running("http://server.test/mcp")

    def refuse(request):
        raise httpx.ConnectError("refused")

    _answer_with(monkeypatch, refuse)
    assert not await smoke_lib.is_running("http://server.test/mcp")

    def broken(request):
        raise httpx.ReadError("cut off")

    # Listening but broken must not look like a profile that is off.
    _answer_with(monkeypatch, broken)
    assert await smoke_lib.is_running("http://server.test/mcp")


def test_small_pdf_reads_back_as_its_text(monkeypatch):
    # The script imports its neighbours as top-level modules, as when it is run.
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    smoke_claims = importlib.import_module("smoke_claims")
    found = extract_pdf(smoke_claims.small_pdf("SMOKE-MARK 1"))
    assert (found.text.strip(), found.pages) == ("SMOKE-MARK 1", 1)


@pytest.fixture
def smoke_claims(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    return importlib.import_module("smoke_claims")


async def test_the_claims_login_is_the_tool_servers_own(
    smoke_claims, tmp_path, monkeypatch
):
    env = tmp_path / ".env"
    env.write_text("CLAIMS_PROCESSING_CLIENT_SECRET=dummy-claims\n")
    sent = []

    def handler(request):
        sent.append({k: v[0] for k, v in parse_qs(request.content.decode()).items()})
        return httpx.Response(200, json={"access_token": "token"})

    _answer_with(monkeypatch, handler)
    assert await smoke_claims.claims_token(env) == "token"
    assert sent == [
        {
            "grant_type": "client_credentials",
            "client_id": "claims-processing",
            "client_secret": "dummy-claims",
        }
    ]


@pytest.mark.parametrize(("status", "ok"), [(403, True), (401, False), (200, False)])
async def test_the_claims_login_must_be_forbidden_to_upload_and_fetch(
    smoke_claims, monkeypatch, status, ok
):
    sent, results = [], []

    def handler(request):
        sent.append(
            (request.method, request.url.path, request.headers["authorization"])
        )
        return httpx.Response(status)

    _answer_with(monkeypatch, handler)
    monkeypatch.setattr(
        smoke_claims, "check", lambda name, ok, detail="": results.append(ok)
    )
    await smoke_claims.check_claims_login("claims", "C-000001", "DOC-000009", b"%PDF")
    assert sent == [
        ("POST", "/claims/C-000001/documents", "Bearer claims"),
        ("GET", "/documents/DOC-000009/file", "Bearer claims"),
    ]
    assert results == [ok, ok]
