"""scripts/smoke_admin.py when it is cut short, with the insurer stubbed out."""

import importlib
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
LEFT_CHANGED = "The insurer was left changed"
CANCELLED = {"status": "cancelled", "refund_pence": 100}


@pytest.fixture
def run(monkeypatch):
    # The script imports its neighbours as top-level modules, as when it is run.
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    smoke_admin = importlib.import_module("smoke_admin")
    monkeypatch.setattr(smoke_admin, "check", lambda *args: None)

    async def check_reset(*, cancelled=CANCELLED, state=None, snapshot=200, reset=200):
        async def find_member(token):
            return "M-000001", {"policy": {"policy_id": "P-000001"}}, {}

        async def call(token, tool, args):
            calls.append(tool)
            if isinstance(cancelled, Exception):
                raise cancelled
            return cancelled

        async def read_state(password):
            if calls and isinstance(state, Exception):
                raise state
            return {"table cancellations": list(calls)}

        def answer(request):
            code = snapshot if request.url.path.endswith("snapshot") else reset
            if isinstance(code, Exception):
                raise code
            return httpx.Response(code)

        calls = []
        monkeypatch.setattr(smoke_admin.smoke_servicing, "find_member", find_member)
        monkeypatch.setattr(smoke_admin.smoke_servicing, "call", call)
        monkeypatch.setattr(smoke_admin, "read_state", read_state)
        transport = httpx.MockTransport(answer)
        async with httpx.AsyncClient(
            base_url="http://admin.test", transport=transport
        ) as http:
            try:
                await smoke_admin.check_reset(http, {}, "password", "token", None)
            finally:
                run.calls = calls

    run = check_reset
    return run


@pytest.mark.parametrize(
    "failure",
    [
        # the change may have been made before the answer was lost
        {"cancelled": RuntimeError("cut off")},
        {"state": RuntimeError("cut off")},
        {"reset": httpx.ConnectError("cut off")},
    ],
    ids=["change", "read", "reset"],
)
async def test_a_failure_before_the_reset_says_the_insurer_was_left_changed(
    run, capsys, failure
):
    with pytest.raises((RuntimeError, httpx.ConnectError), match="cut off"):
        await run(**failure)
    out = capsys.readouterr().out
    assert LEFT_CHANGED in out
    assert "'smoke'" in out


async def test_a_refused_reset_says_the_insurer_was_left_changed(run, capsys):
    await run(reset=503)
    assert LEFT_CHANGED in capsys.readouterr().out


async def test_a_run_that_resets_says_nothing_of_the_kind(run, capsys):
    await run()
    assert run.calls == ["cancel_policy"]
    assert LEFT_CHANGED not in capsys.readouterr().out


async def test_nothing_is_changed_without_a_snapshot_to_go_back_to(run, capsys):
    await run(snapshot=503)
    assert run.calls == []
    assert LEFT_CHANGED not in capsys.readouterr().out
