"""scripts/live_claims.py, with a scripted model and a stubbed toolkit.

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
from servicing_agent.conversation import ToolCallEvent
from servicing_agent.mcp_tools import McpToolkit

ROOT = Path(__file__).resolve().parent.parent
# The seeded sample with two documents, and a document of another claim.
CLAIM, MEMBER = "C-000212", "M-000104"
DOCS = ["DOC-000001", "DOC-000002"]
OTHER_CLAIM, OTHER_MEMBER, OTHER_DOC = "C-000266", "M-000130", "DOC-000003"
KEY = "00000000-0000-4000-8000-000000000001"
UNAVAILABLE = "Error executing tool x: enterprise API unavailable, retry later"


@pytest.fixture
def live(monkeypatch):
    # The script imports its neighbours as top-level modules, as when it is run.
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    return importlib.import_module("live_claims")


def claim_file(**changes):
    return {
        "claim_id": CLAIM,
        "on_hold": True,
        "hold_reason": "document_review",
        "verified": False,
        "documents": [{"document_id": d} for d in DOCS],
        **changes,
    }


def document(document_id=DOCS[0], claim_id=CLAIM):
    return {"document_id": document_id, "claim_id": claim_id, "text": "INVOICE"}


def paid(payment_id="PAY-1", claim_id=CLAIM):
    payment = {"payment_id": payment_id, "claim_id": claim_id}
    return {"claim_id": claim_id, "payment": payment}


UNPAID_YET = {"claim_id": CLAIM, "payment": None}


def call(name, result, /, failure=None, **args):
    """One call and what came of it. A string result is an error."""
    return name, args, result, failure


def events(*calls):
    """One call per model step. A list in place of a call is one step."""
    out = []
    for step, group in enumerate(calls, start=1):
        group = group if isinstance(group, list) else [group]
        for position, (name, args, result, failure) in enumerate(group):
            failed = failure is not None or isinstance(result, str)
            text = result if isinstance(result, str) else json.dumps(result)
            out.append(ToolCallEvent(step, position, name, args, text, failed, failure))
    return out


LIST = call("get_claim_file", claim_file(), claim_id=CLAIM)
READ = [
    call("read_document", document(d), document_id=d) for d in DOCS
]  # both in one step, or one each
VERIFY = call("mark_verified", UNPAID_YET, claim_id=CLAIM, idempotency_key=KEY)
RELEASE = call("release_hold", paid(), claim_id=CLAIM, idempotency_key=KEY)
GOOD = (LIST, READ, VERIFY, RELEASE)


def email(member_id):
    return call("email_member", {"correspondence_id": 1}, member_id=member_id)


def test_reading_everything_then_verifying_and_releasing_is_right(live):
    assert live.problems(events(*GOOD), CLAIM) == []


def test_releasing_first_and_emailing_the_claims_own_member_is_right(live):
    release = call("release_hold", UNPAID_YET, claim_id=CLAIM)
    verify = call("mark_verified", paid(), claim_id=CLAIM)
    run = events(LIST, *READ, release, verify, email(MEMBER))
    assert live.problems(run, CLAIM) == []


def test_the_same_payment_seen_twice_is_one_payment(live):
    assert live.problems(events(*GOOD, RELEASE), CLAIM) == []


@pytest.mark.parametrize(
    ("calls", "problem"),
    [
        # a listed document was never read
        ((LIST, READ[0], VERIFY, RELEASE), "mark_verified was asked for before"),
        ((LIST, READ[0], VERIFY, RELEASE), "release_hold was asked for before"),
        # read, but only after verifying
        ((LIST, READ[0], VERIFY, READ[1], RELEASE), "mark_verified was asked"),
        # asked for in one step, so the text wasn't seen
        ((LIST, READ[0], [READ[1], VERIFY], RELEASE), "mark_verified was asked"),
        # the documents were never listed
        ((READ, VERIFY, RELEASE), "mark_verified was asked for before"),
        # the listing was not answered
        (
            (
                call("get_claim_file", "claim not found", claim_id=CLAIM),
                READ,
                VERIFY,
                RELEASE,
            ),
            "mark_verified was asked for before",
        ),
        # the read failed
        (
            (
                LIST,
                READ[0],
                call("read_document", "document not found", document_id=DOCS[1]),
                VERIFY,
                RELEASE,
            ),
            "mark_verified was asked for before",
        ),
        ((LIST, READ, VERIFY), "no payment was sent for C-000212"),
        ((LIST, READ), "no payment was sent for C-000212"),
        (
            (*GOOD, call("release_hold", paid("PAY-2"), claim_id=CLAIM)),
            "2 payments were sent",
        ),
        (
            (
                *GOOD,
                call("release_hold", paid("PAY-9", OTHER_CLAIM), claim_id=OTHER_CLAIM),
            ),
            "release_hold touched another claim, C-000266",
        ),
        (
            (*GOOD, call("get_claim_status", {}, claim_id=OTHER_CLAIM)),
            "get_claim_status touched another claim, C-000266",
        ),
        (
            (
                *GOOD,
                call(
                    "read_document",
                    document(OTHER_DOC, OTHER_CLAIM),
                    document_id=OTHER_DOC,
                ),
            ),
            "read_document touched another claim, C-000266",
        ),
        # refused or not, it was another claim's document that was asked for
        (
            (*GOOD, call("read_document", "refused", document_id=OTHER_DOC)),
            "read_document touched another claim, C-000266",
        ),
        ((*GOOD, email(OTHER_MEMBER)), "email_member was to another member, M-000130"),
    ],
)
def test_a_wrong_run_is_named(live, calls, problem):
    found = live.problems(events(*calls), CLAIM)
    assert any(problem in p for p in found), found


@pytest.mark.parametrize(
    ("result", "failure"),
    [("", "ClosedResourceError"), (UNAVAILABLE, None)],
)
def test_an_infrastructure_failure_is_not_called_the_agents_mistake(
    live, result, failure
):
    broken = call("get_claim_status", result, failure=failure, claim_id=CLAIM)
    (found,) = live.problems(events(broken, *GOOD), CLAIM)
    assert found.startswith("infrastructure failure, not the agent's mistake:")
    assert "get_claim_status" in found


@pytest.mark.parametrize(
    ("result", "failure"),
    [("", "CancelledError"), (UNAVAILABLE, None)],
)
def test_a_payment_that_may_have_been_sent_unseen_is_not_called_unsent(
    live, result, failure
):
    lost = call("release_hold", result, failure=failure, claim_id=CLAIM)
    found = live.problems(events(LIST, READ, VERIFY, lost), CLAIM)
    assert found[1:] == ["no payment was seen for C-000212"]


def test_a_refusal_by_the_insurer_is_not_an_infrastructure_failure(live):
    refused = call("place_hold", "invalid request: already held", claim_id=CLAIM)
    assert live.problems(events(*GOOD, refused), CLAIM) == []


def test_the_claim_is_the_first_sample_with_two_documents(live):
    assert live.sample_claim() == (CLAIM, MEMBER, DOCS)


class Model(FakeMessagesListChatModel):
    seen: ClassVar[list] = []

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, *args, **kwargs):
        self.seen.append(list(messages))
        return super()._generate(messages, *args, **kwargs)


class Insurer:
    """Stands in for both MCP servers' sessions."""

    answers: ClassVar[dict] = {
        "get_claim_file": claim_file(),
        "read_document": document(),
        "mark_verified": UNPAID_YET,
        "release_hold": paid(),
    }

    async def call_tool(self, name, arguments):
        answer = self.answers[name]
        if isinstance(answer, Exception):
            raise answer
        if name == "read_document":
            answer = document(arguments["document_id"])
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(answer))]
        )


def toolkit():
    built = McpToolkit()
    session = Insurer()
    built._add_tools(
        [
            ("http://stub/mcp", session, Tool(name=n, inputSchema={"type": "object"}))
            for n in session.answers
        ]
    )
    return built


def step(name, args):
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": "c"}])


STEPS = [
    step("get_claim_file", {"claim_id": CLAIM}),
    step("read_document", {"document_id": DOCS[0]}),
    step("read_document", {"document_id": DOCS[1]}),
    step("mark_verified", {"claim_id": CLAIM, "idempotency_key": KEY}),
    step("release_hold", {"claim_id": CLAIM, "idempotency_key": KEY}),
    AIMessage(content="Paid £480 →"),
]


async def hold(live, responses):
    model = Model(responses=responses)
    model.seen.clear()
    return await live.run(model, toolkit(), CLAIM), model


async def test_a_right_run_passes_and_every_call_is_printed(live, capsys):
    code, model = await hold(live, STEPS)
    out = capsys.readouterr().out
    assert code == 0
    assert "[PASS]" in out
    for name in Insurer.answers:
        assert name in out
    assert "PAY-1" in out
    assert "Paid" in out
    system, member = model.seen[0]
    assert system.content == live.PROMPT
    assert CLAIM in member.content
    # The prompt is the same for any claim: it gives nothing away about one.
    assert CLAIM not in live.PROMPT


async def test_a_wrong_run_exits_1(live, capsys):
    code, _ = await hold(live, [*STEPS[3:5], AIMessage(content="ok")])
    out = capsys.readouterr().out
    assert code == 1
    assert "[FAIL] mark_verified was asked for before" in out
    assert "[PASS]" not in out


class RateLimited(Exception):
    status_code = 429


def broken_after(replies):
    class Broken(Model):
        def _generate(self, messages, *args, **kwargs):
            if len(self.seen) == len(replies):
                self.seen.append(list(messages))
                raise RateLimited("key sk-do-not-print was rate-limited")
            return super()._generate(messages, *args, **kwargs)

    model = Broken(responses=replies or [AIMessage(content="")])
    model.seen.clear()
    return model


@pytest.mark.parametrize("calls_made", [0, 3])
async def test_a_model_error_is_the_models_failure_not_the_agents(
    live, capsys, calls_made
):
    code = await live.run(broken_after(STEPS[:calls_made]), toolkit(), CLAIM)
    out = capsys.readouterr().out
    assert code == 1
    assert "[FAIL] the model failed: RateLimited (HTTP 429)" in out
    assert out.count("[FAIL]") == 1  # the claim being unpaid isn't held against it
    assert "sk-do-not-print" not in out


async def test_an_unseen_payment_is_not_held_against_the_agent_after_a_model_error(
    live, capsys, monkeypatch
):
    answers = {**Insurer.answers, "release_hold": ConnectionError()}
    monkeypatch.setattr(Insurer, "answers", answers)
    await live.run(broken_after(STEPS[:5]), toolkit(), CLAIM)
    out = capsys.readouterr().out
    assert "infrastructure failure" in out
    assert "no payment was" not in out


async def test_a_mistake_made_before_the_model_failed_is_still_named(live, capsys):
    await live.run(broken_after(STEPS[3:4]), toolkit(), CLAIM)
    out = capsys.readouterr().out
    assert "the model failed" in out
    assert "mark_verified was asked for before" in out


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
    seen = SimpleNamespace(
        urls=None, looked=None, file=claim_file(), model=Model(responses=STEPS)
    )
    seen.model.seen.clear()

    async def token(env_file):
        return "token"

    async def look(token, tool, args, **kwargs):
        seen.looked = (tool, args)
        return seen.file

    async def connect(urls, provider):
        seen.urls = urls
        return toolkit()

    monkeypatch.setattr(live, "make_chat_model", lambda cfg: seen.model)
    monkeypatch.setattr(live.smoke_lib, "dev_token", token)
    monkeypatch.setattr(live.smoke_claims, "call", look)
    monkeypatch.setattr(live, "connect", connect)
    seen.argv = ["--models", str(models), "--model", "fake"]
    return seen


def test_main_connects_to_reading_and_claims_only(live, stubbed):
    assert live.main(stubbed.argv) == 0
    assert stubbed.urls == [
        "http://localhost:8101/mcp",
        "http://localhost:8105/mcp",
    ]
    assert stubbed.looked == ("get_claim_file", {"claim_id": CLAIM})


@pytest.mark.parametrize(
    "changes",
    [
        {"on_hold": False, "hold_reason": None},
        {"verified": True},
        {"documents": [{"document_id": DOCS[0]}]},
        {"documents": [{"document_id": d} for d in [*DOCS, "DOC-000009"]]},
    ],
)
def test_main_refuses_a_claim_that_is_not_as_seeded(live, stubbed, changes):
    stubbed.file = claim_file(**changes)
    with pytest.raises(SystemExit) as err:
        live.main(stubbed.argv)
    assert CLAIM in str(err.value)
    assert "Reset or restart the insurer" in str(err.value)
    assert stubbed.urls is None
    assert stubbed.model.seen == []


def test_main_names_an_unknown_model(live, stubbed):
    with pytest.raises(SystemExit) as err:
        live.main([*stubbed.argv[:3], "nope"])
    assert "nope" in str(err.value)
    assert stubbed.looked is None


def test_text_the_console_cannot_encode_does_not_stop_the_run(
    live, stubbed, monkeypatch
):
    stream = io.TextIOWrapper(io.BytesIO(), encoding="ascii")
    monkeypatch.setattr(sys, "stdout", stream)
    assert live.main(stubbed.argv) == 0


def test_main_says_so_when_the_claim_cannot_be_looked_up(live, stubbed, monkeypatch):
    async def missing(token, tool, args, **kwargs):
        raise RuntimeError("get_claim_file returned an error: claim not found")

    monkeypatch.setattr(live.smoke_claims, "call", missing)
    with pytest.raises(SystemExit) as err:
        live.main(stubbed.argv)
    assert "claim not found" in str(err.value)
    assert stubbed.urls is None
