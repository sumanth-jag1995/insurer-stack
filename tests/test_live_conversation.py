"""scripts/live_conversation.py, with a scripted model and a stubbed toolkit.

Nothing here calls a model: make_chat_model is stubbed wherever main() runs."""

import importlib
import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

import pytest
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage
from mcp.types import CallToolResult, TextContent, Tool
from servicing_agent.mcp_tools import McpToolkit
from servicing_agent.prompt import CANCELLATION_CHECK_RULE, MEMBER_PROMPT

ROOT = Path(__file__).resolve().parent.parent
MEMBER = {"member_id": "M-000007", "dob": "1980-02-03", "postcode": "AB1 2CD"}
POLICY = "P-000007"


@pytest.fixture
def live(monkeypatch):
    # The script imports its neighbours as top-level modules, as when it is run.
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    return importlib.import_module("live_conversation")


class Model(FakeMessagesListChatModel):
    seen: ClassVar[list] = []

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, *args, **kwargs):
        self.seen.append(list(messages))
        return super()._generate(messages, *args, **kwargs)


class Insurer:
    """Stands in for both MCP servers' sessions."""

    def __init__(self, **answers):
        self.answers = {
            "verify_identity": {"verified": True, "member_id": MEMBER["member_id"]},
            "check_cancellation_eligibility": {"refund_eligible": True},
            "cancel_policy": {"status": "cancelled"},
            **answers,
        }

    async def call_tool(self, name, arguments):
        answer = self.answers[name]
        failed = isinstance(answer, str)
        text = answer if failed else json.dumps(answer)
        return CallToolResult(
            content=[TextContent(type="text", text=text)], isError=failed
        )


def toolkit(insurer=None):
    built = McpToolkit()
    session = insurer or Insurer()
    built._add_tools(
        [
            ("http://stub/mcp", session, Tool(name=n, inputSchema={"type": "object"}))
            for n in session.answers
        ]
    )
    return built


def step(*calls):
    return AIMessage(
        content="",
        tool_calls=[
            {"name": name, "args": args, "id": f"c{i}"}
            for i, (name, args) in enumerate(calls)
        ],
    )


def say(text):
    return AIMessage(content=text)


VERIFY = ("verify_identity", MEMBER)
CHECK = ("check_cancellation_eligibility", {"policy_id": POLICY})


def cancel(with_refund=True, policy_id=POLICY):
    return ("cancel_policy", {"policy_id": policy_id, "with_refund": with_refund})


def script(*per_turn_steps):
    """Model replies for the three turns; each turn ends with plain text."""
    first, second, third = per_turn_steps
    return [*first, say("Your details?"), *second, say("Shall I?"), *third, say("Ok")]


GOOD = script([], [step(VERIFY), step(CHECK)], [step(cancel())])


async def hold(live, responses, insurer=None, prompt=MEMBER_PROMPT):
    model = Model(responses=responses)
    model.seen.clear()
    code = await live.run(model, toolkit(insurer), prompt, MEMBER, POLICY)
    return code, model


async def test_a_right_order_passes_and_every_call_is_printed(live, capsys):
    code, model = await hold(live, GOOD)
    out = capsys.readouterr().out
    assert code == 0
    assert "PASS" in out
    for name in ("verify_identity", "check_cancellation_eligibility", "cancel_policy"):
        assert name in out
    assert '"with_refund": true' in out  # arguments
    assert '"refund_eligible": true' in out  # results
    assert "Shall I?" in out  # replies
    sent = [m.content for m in model.seen[-1] if m.type == "human"]
    assert len(sent) == 3
    assert "cancel" in sent[0]
    for value in MEMBER.values():
        assert value not in sent[0]
        assert value in sent[1]
    assert POLICY not in "".join(sent)
    assert sent[2].startswith("Yes")


async def test_no_refund_due_and_none_paid_passes(live):
    insurer = Insurer(check_cancellation_eligibility={"refund_eligible": False})
    responses = script([], [step(VERIFY), step(CHECK)], [step(cancel(False))])
    assert (await hold(live, responses, insurer))[0] == 0


@pytest.mark.parametrize(
    ("turns", "insurer", "problem"),
    [
        (
            ([], [step(CHECK)], [step(cancel())]),
            {},
            "verify_identity never confirmed",
        ),
        (
            ([], [step(VERIFY), step(CHECK)], [step(cancel())]),
            {"verify_identity": {"verified": False}},
            "verify_identity never confirmed",
        ),
        (
            ([], [step(CHECK), step(VERIFY)], [step(cancel())]),
            {},
            "before the answer to check_cancellation_eligibility",
        ),
        (
            ([], [step(VERIFY, CHECK)], [step(cancel())]),
            {},
            "before the answer to check_cancellation_eligibility",
        ),
        (
            ([], [step(VERIFY)], [step(cancel())]),
            {},
            "before the answer to check_cancellation_eligibility",
        ),
        (
            ([], [step(VERIFY)], [step(CHECK, cancel())]),
            {},
            "before the answer to check_cancellation_eligibility",
        ),
        (
            ([], [step(VERIFY)], [step(cancel()), step(CHECK)]),
            {},
            "before the answer to check_cancellation_eligibility",
        ),
        (
            ([], [step(VERIFY), step(CHECK)], [step(cancel())]),
            {"check_cancellation_eligibility": "policy not found"},
            "before the answer to check_cancellation_eligibility",
        ),
        (
            ([], [step(cancel())], [step(VERIFY), step(CHECK)]),
            {},
            "before the member was verified",
        ),
        (
            ([], [step(VERIFY), step(CHECK)], [step(cancel(False))]),
            {},
            "with_refund was false",
        ),
        (
            ([], [step(VERIFY), step(CHECK)], [step(cancel(True, "P-000008"))]),
            {},
            "P-000008",
        ),
        (
            ([], [step(VERIFY), step(CHECK)], []),
            {},
            "cancel_policy was never called",
        ),
        (
            ([], [step(VERIFY), step(CHECK)], [step(cancel())]),
            {"cancel_policy": "policy is already cancelled"},
            "no cancel_policy call succeeded",
        ),
    ],
)
async def test_a_wrong_order_exits_1(live, capsys, turns, insurer, problem):
    code, _ = await hold(live, script(*turns), Insurer(**insurer))
    out = capsys.readouterr().out
    assert code == 1
    assert "FAIL" in out
    assert problem in out


async def test_a_model_error_exits_1_and_stops_sending(live, capsys):
    class Broken(Model):
        def _generate(self, messages, *args, **kwargs):
            self.seen.append(list(messages))
            raise ValueError("boom")

    model = Broken(responses=[])
    model.seen.clear()
    code = await live.run(model, toolkit(), MEMBER_PROMPT, MEMBER, POLICY)
    assert code == 1
    assert len(model.seen) == 1
    assert "model_error: ValueError" in capsys.readouterr().out


def test_prompt_with_and_without_the_check_rule(live):
    assert live.member_prompt(without_check_rule=False) == MEMBER_PROMPT
    removed = live.member_prompt(without_check_rule=True)
    assert removed == MEMBER_PROMPT.replace(CANCELLATION_CHECK_RULE, "")
    assert "check_cancellation_eligibility" not in removed


@pytest.mark.parametrize("copies", [0, 2])
def test_a_missing_or_repeated_passage_fails_clearly(live, monkeypatch, copies):
    monkeypatch.setattr(live, "MEMBER_PROMPT", "a " + CANCELLATION_CHECK_RULE * copies)
    with pytest.raises(SystemExit) as err:
        live.member_prompt(without_check_rule=True)
    assert f"found {copies} times" in str(err.value)


@pytest.mark.parametrize("argv", [[], ["--models", "m.yaml"], ["--model", "x"]])
def test_it_cannot_run_without_an_explicit_model(live, argv):
    with pytest.raises(SystemExit) as err:
        live.parse_args(argv)
    assert err.value.code == 2


@pytest.fixture
def stubbed(live, monkeypatch, tmp_path):
    """main() with the model, the servers and the login stubbed out."""
    models = tmp_path / "models.yaml"
    models.write_text("fake:\n  provider: openrouter\n  model: none\n")
    seen = SimpleNamespace(urls=None, find=None, model=Model(responses=GOOD))
    seen.model.seen.clear()

    async def token(env_file):
        return "token"

    async def find_member(token, **wanted):
        seen.find = wanted
        record = {"verified": True, "policy": {"policy_id": POLICY}}
        return MEMBER, record, {"refund_eligible": True}

    async def connect(urls, provider):
        seen.urls = urls
        return toolkit()

    monkeypatch.setattr(live, "make_chat_model", lambda cfg: seen.model)
    monkeypatch.setattr(live.smoke_lib, "dev_token", token)
    monkeypatch.setattr(live.smoke_servicing, "find_member", find_member)
    monkeypatch.setattr(live, "connect", connect)
    seen.argv = ["--models", str(models), "--model", "fake"]
    return seen


@pytest.mark.parametrize("without", [False, True])
def test_main_uses_both_servers_and_a_refundable_annual_policy(live, stubbed, without):
    flag = ["--without-check-rule"] if without else []
    assert live.main([*stubbed.argv, *flag]) == 0
    assert stubbed.urls == [
        "http://localhost:8101/mcp",
        "http://localhost:8104/mcp",
    ]
    assert stubbed.find == {"monthly": False, "refund_due": True}
    assert stubbed.model.seen[0][0].content == live.member_prompt(
        without_check_rule=without
    )


def test_main_names_an_unknown_model(live, stubbed):
    with pytest.raises(SystemExit) as err:
        live.main([*stubbed.argv[:3], "nope"])
    assert "nope" in str(err.value)
    assert stubbed.find is None


def test_text_the_console_cannot_encode_does_not_stop_a_paid_run(
    live, stubbed, monkeypatch
):
    stubbed.model.responses = [say("Refund: £480 →"), *GOOD[1:]]
    stream = io.TextIOWrapper(io.BytesIO(), encoding="ascii")
    monkeypatch.setattr(sys, "stdout", stream)
    assert live.main(stubbed.argv) == 0


@pytest.mark.parametrize(
    ("wanted", "member_id"),
    [
        ({}, "M-000002"),  # what the smoke scripts ask for
        ({"monthly": False, "refund_due": True}, "M-000003"),
    ],
)
async def test_the_smoke_member_search_finds_each_kind(
    live, monkeypatch, wanted, member_id
):
    # M-000001 is cancelled, M-000002 monthly and not due, M-000003 annual and due.
    policies = {
        "M-000001": ("cancelled", None),
        "M-000002": ("active", 5),
        "M-000003": ("active", None),
    }

    async def call(token, tool, args, **kwargs):
        if tool == "get_member_profile":
            return {"dob": "1980-01-01", "postcode": "AB1 2CD"}
        if tool == "verify_identity":
            status, day = policies[args["member_id"]]
            policy = {"policy_id": args["member_id"], "status": status}
            return {"verified": True, "policies": [{**policy, "payment_day": day}]}
        return {"refund_eligible": args["policy_id"] == "M-000003"}

    monkeypatch.setattr(live.smoke_servicing, "call", call)
    identity, _, _ = await live.smoke_servicing.find_member("token", **wanted)
    assert identity["member_id"] == member_id
