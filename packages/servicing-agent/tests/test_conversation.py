import asyncio
import json
import re
from datetime import timedelta

import pytest
from langchain_core.messages import (
    AIMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langgraph.prebuilt import ToolNode
from mcp.server.fastmcp import FastMCP
from servicing_agent import mcp_tools
from servicing_agent.agent import ServicingAgent
from servicing_agent.conversation import TokenUsage, ToolCallEvent, TurnResult
from servicing_agent.mcp_tools import ToolCallRecord, connect
from servicing_agent.prompt import SYSTEM_PROMPT

STATUS = "core-read_get_claim_status"
BROKEN_TEXT = "Error executing tool core-read.broken: backend unavailable"


@pytest.fixture
async def toolkit(serve, make_server):
    url, _ = await serve(make_server())
    tk = await connect(url, None)
    yield tk
    await tk.close()


@pytest.fixture
async def timed_toolkit(serve):
    """``wait`` answers after ``seconds`` and logs its label when done."""
    server = FastMCP("timed")
    done: list[str] = []

    @server.tool(name="timed.wait", description="Waits.")
    async def wait(seconds: float, label: str) -> str:
        await asyncio.sleep(seconds)
        done.append(label)
        return f"waited {label}"

    url, _ = await serve(server)
    tk = await connect(url, None)
    yield tk, done
    await tk.close()


def ask(*calls, **kwargs) -> AIMessage:
    """One model message requesting ``(name, args, id)`` calls."""
    return AIMessage(
        content="",
        tool_calls=[{"name": n, "args": a, "id": i} for n, a, i in calls],
        **kwargs,
    )


def assert_every_call_answered(messages) -> None:
    """Each assistant tool request is directly followed by its answers."""
    waiting: list[str] = []
    for message in messages:
        if isinstance(message, ToolMessage):
            assert waiting, "a tool answer without a request"
            assert message.tool_call_id == waiting.pop(0)
            continue
        assert waiting == []
        if isinstance(message, AIMessage):
            assert message.invalid_tool_calls == []
            waiting = [c["id"] for c in message.tool_calls]
    assert waiting == []


def shape(messages) -> list[tuple[str, str]]:
    return [(m.type, m.content) for m in messages]


async def test_history_is_kept_between_turns(toolkit, make_model):
    model = make_model(
        script=[
            ask(("comms_send_message", {"member_id": "M-1", "body": "hi"}, "c1")),
            AIMessage(content="Sent."),
            AIMessage(content="You asked me to say hi."),
        ]
    )
    conversation = ServicingAgent(model, toolkit).start_conversation()
    first = await conversation.send("Say hi to M-1")
    second = await conversation.send("What did I ask?")
    assert first == TurnResult(
        text="Sent.",
        stop_reason="final",
        error=None,
        steps=2,
        tool_calls=[ToolCallRecord("comms.send_message", True)],
        usage=None,
    )
    assert (second.text, second.steps, second.tool_calls) == (
        "You asked me to say hi.",
        1,
        [],
    )
    assert shape(model.seen[2]) == [
        ("system", SYSTEM_PROMPT),
        ("human", "Say hi to M-1"),
        ("ai", ""),
        ("tool", "queued for M-1"),
        ("ai", "Sent."),
        ("human", "What did I ask?"),
    ]
    assert_every_call_answered(model.seen[2])


async def test_custom_prompt_is_used(toolkit, make_model):
    model = make_model()
    agent = ServicingAgent(model, toolkit, system_prompt="Talk to the member.")
    await agent.start_conversation().send("Hello")
    await agent.run("Hello")
    for seen in model.seen:
        assert [m.content for m in seen if isinstance(m, SystemMessage)] == [
            "Talk to the member."
        ]


async def test_default_prompt_is_unchanged(toolkit, make_model):
    model = make_model()
    agent = ServicingAgent(model, toolkit)
    await agent.start_conversation().send("Hello")
    await agent.run("Hello")
    assert [seen[0].content for seen in model.seen] == [SYSTEM_PROMPT] * 2


async def test_hook_gets_exact_events(toolkit, make_model):
    # The model repeats the ID "c1" in every step.
    model = make_model(
        script=[
            ask(("core-read_broken", {"claim_id": "C-1"}, "c1")),
            ask(("comms_send_message", {"member_id": "M-1", "body": "a"}, "c1")),
            AIMessage(content="ok"),
            ask(("comms_send_message", {"member_id": "M-2", "body": "b"}, "c1")),
            ask(("nope", {"q": 1}, "c1")),
            AIMessage(content="ok"),
        ]
    )
    events: list[ToolCallEvent] = []
    conversation = ServicingAgent(model, toolkit).start_conversation(
        on_tool_call=events.append
    )
    await conversation.send("one")
    await conversation.send("two")
    unknown = events.pop()
    assert events == [
        ToolCallEvent(
            step=1,
            position=0,
            name="core-read.broken",
            args={"claim_id": "C-1"},
            result_text=BROKEN_TEXT,
            is_error=True,
            failure=None,
        ),
        ToolCallEvent(
            step=2,
            position=0,
            name="comms.send_message",
            args={"member_id": "M-1", "body": "a"},
            result_text="queued for M-1",
            is_error=False,
            failure=None,
        ),
        ToolCallEvent(
            step=4,
            position=0,
            name="comms.send_message",
            args={"member_id": "M-2", "body": "b"},
            result_text="queued for M-2",
            is_error=False,
            failure=None,
        ),
    ]
    # An earlier outcome with the same ID is not matched to this call.
    assert (unknown.step, unknown.name, unknown.args) == (5, "nope", {"q": 1})
    assert "queued for" not in unknown.result_text


async def test_a_repeated_identical_call_gets_its_own_result(serve, make_model):
    # Same ID, name and arguments in two steps and two turns.
    server = FastMCP("count")
    count = 0

    @server.tool(name="cancel", description="Cancels.")
    def cancel(policy: str) -> str:
        nonlocal count
        count += 1
        if count > 1:
            raise ValueError(f"already cancelled, attempt {count}")
        return "cancelled"

    url, _ = await serve(server)
    again = [ask(("cancel", {"policy": "P"}, "c1")) for _ in range(3)]
    model = make_model(script=[*again[:2], AIMessage(content="ok"), again[2]])
    events: list[ToolCallEvent] = []
    async with await connect(url, None) as toolkit:
        conversation = ServicingAgent(model, toolkit).start_conversation(
            on_tool_call=events.append
        )
        await conversation.send("one")
        await conversation.send("two")
    refused = "Error executing tool cancel: already cancelled, attempt "
    assert [(e.step, e.is_error, e.result_text) for e in events] == [
        (1, False, "cancelled"),
        (2, True, f"{refused}2"),
        (4, True, f"{refused}3"),
    ]


async def test_hook_text_is_raw(toolkit, make_model):
    model = make_model(
        script=[
            ask(("big", {}, "c1"), ("core-read_broken", {"claim_id": "C1"}, "c2")),
        ]
    )
    events: list[ToolCallEvent] = []
    await (
        ServicingAgent(model, toolkit)
        .start_conversation(on_tool_call=events.append)
        .send("go")
    )
    big, broken = events
    assert big.result_text == "x" * 20000
    assert (big.is_error, big.failure) == (False, None)
    assert broken.result_text == BROKEN_TEXT
    assert (broken.is_error, broken.failure) == (True, None)
    # The model still gets the prefixed, bounded text.
    shown = [m.content for m in model.seen[1] if isinstance(m, ToolMessage)]
    assert shown == ["x" * 8000, f"Tool error: {BROKEN_TEXT}"]


async def test_hook_order_is_requested_order(timed_toolkit, make_model):
    toolkit, done = timed_toolkit
    slow = {"seconds": 0.3, "label": "slow"}
    fast = {"seconds": 0, "label": "fast"}
    model = make_model(
        script=[ask(("timed_wait", slow, "c1"), ("timed_wait", fast, "c2"))]
    )
    events: list[ToolCallEvent] = []
    conversation = ServicingAgent(model, toolkit).start_conversation(
        on_tool_call=events.append
    )
    await conversation.send("go")
    assert done == ["fast", "slow"]  # really finished in the other order
    assert [(e.step, e.position, e.args, e.result_text) for e in events] == [
        (1, 0, slow, "waited slow"),
        (1, 1, fast, "waited fast"),
    ]
    await conversation.send("again")
    assert_every_call_answered(model.seen[-1])  # history is in that order too


async def test_one_id_shared_by_parallel_calls_is_not_mixed_up(
    timed_toolkit, make_model
):
    toolkit, _ = timed_toolkit
    slow = {"seconds": 0.3, "label": "slow"}
    fast = {"seconds": 0, "label": "fast"}
    model = make_model(
        script=[
            ask(("timed_wait", slow, ""), ("nope", {}, ""), ("timed_wait", fast, ""))
        ]
    )
    events: list[ToolCallEvent] = []
    await (
        ServicingAgent(model, toolkit)
        .start_conversation(on_tool_call=events.append)
        .send("go")
    )
    assert [(e.position, e.name) for e in events] == [
        (0, "timed.wait"),
        (1, "nope"),
        (2, "timed.wait"),
    ]
    assert events[0].result_text == "waited slow"
    assert "not a valid tool" in events[1].result_text
    assert events[2].result_text == "waited fast"


def requests_with_answers(messages) -> list[tuple[dict, str]]:
    """Each request's arguments with the answer the model is shown for it."""
    assert_every_call_answered(messages)
    calls = [c for m in messages if isinstance(m, AIMessage) for c in m.tool_calls]
    ids = [c["id"] for c in calls]
    assert all(ids) and len(set(ids)) == len(ids), ids
    answers = {m.tool_call_id: m.content for m in messages if m.type == "tool"}
    return [(c["args"], answers[c["id"]]) for c in calls]


@pytest.mark.parametrize("hooked", [True, False])
@pytest.mark.parametrize("call_id", ["a", "", None])
async def test_history_holds_each_answer_against_its_own_call(
    timed_toolkit, make_model, call_id, hooked
):
    toolkit, done = timed_toolkit
    slow = {"seconds": 0.3, "label": "slow"}
    fast = {"seconds": 0, "label": "fast"}
    model = make_model(
        script=[ask(("timed_wait", slow, call_id), ("timed_wait", fast, call_id))]
    )
    events: list[ToolCallEvent] = []
    conversation = ServicingAgent(model, toolkit).start_conversation(
        on_tool_call=events.append if hooked else None
    )
    result = await conversation.send("go")
    assert (result.stop_reason, result.error) == ("final", None)
    assert done == ["fast", "slow"]  # really finished in the other order
    await conversation.send("again")
    answered = [(slow, "waited slow"), (fast, "waited fast")]
    assert requests_with_answers(model.seen[1]) == answered  # within the turn
    assert requests_with_answers(model.seen[2]) == answered  # in the next one
    assert [(e.args, e.result_text) for e in events] == (answered if hooked else [])


@pytest.mark.parametrize("hooked", [True, False])
async def test_unknown_tool_without_an_id_is_an_agent_error(
    toolkit, make_model, hooked
):
    model = make_model(script=[ask(("nope", {"q": 1}, None))])
    events: list[ToolCallEvent] = []
    conversation = ServicingAgent(model, toolkit).start_conversation(
        on_tool_call=events.append if hooked else None
    )
    result = await conversation.send("go")
    assert (result.stop_reason, result.error) == ("final", None)
    ((args, shown),) = requests_with_answers(model.seen[1])
    assert args == {"q": 1}
    assert "nope is not a valid tool" in shown
    assert events == (
        [ToolCallEvent(1, 0, "nope", {"q": 1}, shown, True, None)] if hooked else []
    )


async def test_good_ids_are_kept(toolkit, make_model):
    message = ask(("big", {}, "c1"), ("big", {}, "c2"), ("big", {}, "c1"))
    model = make_model(script=[ask(("big", {}, "x1"), ("big", {}, "x2")), message])
    await ServicingAgent(model, toolkit).start_conversation().send("go")
    first, second = [m for m in model.seen[2] if isinstance(m, AIMessage)]
    assert [c["id"] for c in first.tool_calls] == ["x1", "x2"]
    kept = [c["id"] for c in second.tool_calls]
    assert kept[:2] == ["c1", "c2"]
    # Nine letters and digits: the strictest format a provider asks for.
    assert re.fullmatch(r"[a-zA-Z0-9]{9}", kept[2])
    assert [c["id"] for c in message.tool_calls] == ["c1", "c2", "c1"]  # untouched


@pytest.mark.parametrize(
    ("kind", "id_key", "args_key", "dump"),
    [
        ("tool_use", "id", "input", dict),  # Bedrock, Anthropic
        ("function_call", "call_id", "arguments", json.dumps),  # OpenAI Responses
        ("tool_call", "id", "args", dict),  # LangChain's own format
    ],
)
@pytest.mark.parametrize("call_id", ["a", None])
async def test_ids_in_the_content_change_with_the_calls(
    timed_toolkit, make_model, kind, id_key, args_key, dump, call_id
):
    toolkit, _ = timed_toolkit
    slow = {"seconds": 0.2, "label": "slow"}
    fast = {"seconds": 0, "label": "fast"}
    bad = {"name": "timed_wait", "args": "{oops", "id": call_id, "error": None}
    message = ask(
        ("timed_wait", slow, call_id),
        ("timed_wait", fast, call_id),
        invalid_tool_calls=[bad],
    )
    message.content = [
        {"type": "text", "text": "Looking."},
        {"type": kind, "name": "timed_wait", id_key: call_id, args_key: "{oops"},
        *(
            {"type": kind, "name": "timed_wait", id_key: call_id, args_key: dump(args)}
            for args in (slow, fast)
        ),
    ]
    model = make_model(script=[message])
    conversation = ServicingAgent(model, toolkit).start_conversation()
    await conversation.send("go")
    await conversation.send("again")
    for seen, blocks_kept in ((model.seen[1], 3), (model.seen[2], None)):
        (request,) = [m for m in seen if isinstance(m, AIMessage) and m.tool_calls]
        by_args = {
            json.dumps(b[args_key]): b[id_key]
            for b in request.content
            if b["type"] == kind
        }
        for call in request.tool_calls:
            assert by_args[json.dumps(dump(call["args"]))] == call["id"]
        if blocks_kept:
            assert len(set(by_args.values())) == blocks_kept
    assert requests_with_answers(model.seen[2]) == [
        (slow, "waited slow"),
        (fast, "waited fast"),
    ]


async def test_bedrock_is_sent_matching_unique_ids(timed_toolkit, make_model):
    converse = pytest.importorskip("langchain_aws.chat_models.bedrock_converse")
    toolkit, _ = timed_toolkit
    slow = {"seconds": 0.2, "label": "slow"}
    fast = {"seconds": 0, "label": "fast"}
    message = ask(("timed_wait", slow, "a"), ("timed_wait", fast, "a"))
    message.content = [
        {"type": "tool_use", "name": "timed_wait", "id": "a", "input": args}
        for args in (slow, fast)
    ]
    model = make_model(script=[message])
    conversation = ServicingAgent(model, toolkit).start_conversation()
    await conversation.send("go")
    await conversation.send("again")
    sent, _ = converse._messages_to_bedrock(model.seen[2])
    blocks = [block for m in sent for block in m["content"]]
    uses = [b["toolUse"] for b in blocks if "toolUse" in b]
    results = [b["toolResult"] for b in blocks if "toolResult" in b]
    assert [u["input"] for u in uses] == [slow, fast]
    assert [r["content"] for r in results] == [
        [{"text": "waited slow"}],
        [{"text": "waited fast"}],
    ]
    ids = [u["toolUseId"] for u in uses]
    assert ids == [r["toolUseId"] for r in results]
    assert len(set(ids)) == 2


async def test_run_leaves_ids_alone(toolkit, make_model):
    model = make_model(
        script=[
            ask(("big", {}, "a"), ("big", {}, "a")),
            AIMessage(content="ok"),
            ask(("big", {}, None)),
        ]
    )
    agent = ServicingAgent(model, toolkit)
    agent.start_conversation()
    assert (await agent.run("go")).stop_reason == "final"
    (request,) = [m for m in model.seen[1] if isinstance(m, AIMessage)]
    assert [c["id"] for c in request.tool_calls] == ["a", "a"]
    trace = await agent.run("go")
    assert (trace.stop_reason, trace.error) == ("model_error", "ValidationError")


async def test_hook_runs_before_the_next_model_call(toolkit, make_model):
    order: list[str] = []

    def reply(_messages):
        order.append("model")
        return AIMessage(content="ok")

    model = make_model(script=[ask(("big", {}, "c1")), reply])
    await (
        ServicingAgent(model, toolkit)
        .start_conversation(on_tool_call=lambda _e: order.append("hook"))
        .send("go")
    )
    assert order == ["hook", "model"]


async def test_changing_event_args_does_not_change_history(toolkit, make_model):
    args = {"member_id": "M-1", "body": "hi"}
    model = make_model(script=[ask(("comms_send_message", dict(args), "c1"))])
    await (
        ServicingAgent(model, toolkit)
        .start_conversation(on_tool_call=lambda e: e.args.clear())
        .send("go")
    )
    (request,) = [m for m in model.seen[1] if isinstance(m, AIMessage)]
    assert request.tool_calls[0]["args"] == args


async def test_unknown_tool_is_recorded_as_an_agent_error(toolkit, make_model):
    model = make_model(script=[ask(("delete_everything", {"now": True}, "c1"))])
    events: list[ToolCallEvent] = []
    result = await (
        ServicingAgent(model, toolkit)
        .start_conversation(on_tool_call=events.append)
        .send("go")
    )
    (event,) = events
    assert (event.name, event.args) == ("delete_everything", {"now": True})
    assert event.is_error is True
    assert event.failure is None
    assert "delete_everything is not a valid tool" in event.result_text
    assert result.stop_reason == "final"
    assert result.tool_calls == []  # as run(): it never reached the toolkit


async def test_transport_failure_sets_failure(
    serve, make_server, make_model, monkeypatch
):
    # mcp 1.x does not fail the pending request on an HTTP 401: it times out
    monkeypatch.setattr(mcp_tools, "_READ_TIMEOUT", timedelta(seconds=2))
    expired = False
    url, _ = await serve(make_server(), reject=lambda _auth: expired)

    def expire(_messages):
        nonlocal expired
        expired = True
        return ask((STATUS, {"claim_id": "C-2"}, "c1"))

    model = make_model(script=[ask((STATUS, {"claim_id": "C-1"}, "c1")), expire])
    events: list[ToolCallEvent] = []
    async with await connect(url, None) as toolkit:
        result = await (
            ServicingAgent(model, toolkit)
            .start_conversation(on_tool_call=events.append)
            .send("go")
        )
    ok, failed = events
    assert (ok.is_error, ok.failure) == (False, None)
    assert failed.failure
    assert failed == ToolCallEvent(
        step=2,
        position=0,
        name="core-read.get_claim_status",
        args={"claim_id": "C-2"},
        result_text="",
        is_error=True,
        failure=result.tool_calls[1].failure,
    )
    assert result.stop_reason == "final"


async def test_hook_error_reaches_the_caller(toolkit, make_model):
    error = RuntimeError("x")

    def hook(_event):
        raise error

    model = make_model(script=[ask(("big", {}, "c1"))])
    conversation = ServicingAgent(model, toolkit).start_conversation(on_tool_call=hook)
    with pytest.raises(RuntimeError) as caught:
        await conversation.send("go")
    assert caught.value is error
    assert len(model.seen) == 1  # the turn went no further
    with pytest.raises(RuntimeError, match="closed"):
        await conversation.send("again")


async def test_model_error_then_another_turn_works(toolkit, make_model):
    model = make_model(
        script=[
            ask(("big", {}, "c1")),
            ValueError("secret-in-message"),
            ask(("big", {}, "c1")),
            AIMessage(content="Back again."),
        ]
    )
    events: list[ToolCallEvent] = []
    conversation = ServicingAgent(model, toolkit).start_conversation(
        on_tool_call=events.append
    )
    failed = await conversation.send("one")
    assert (failed.stop_reason, failed.error, failed.steps) == (
        "model_error",
        "ValueError",
        2,
    )
    assert "secret-in-message" not in repr(failed)
    result = await conversation.send("two")
    assert (result.stop_reason, result.text) == ("final", "Back again.")
    assert [m.type for m in model.seen[2]] == ["system", "human", "ai", "tool", "human"]
    assert_every_call_answered(model.seen[-1])
    assert [e.step for e in events] == [1, 3]  # the failed call was step 2


async def test_calls_of_a_step_that_breaks_the_graph_are_recorded(
    timed_toolkit, make_model, monkeypatch
):
    # A call runs, then LangGraph fails to hand over its answer.
    toolkit, _ = timed_toolkit
    one = {"seconds": 0, "label": "one"}
    late = {"seconds": 5, "label": "late"}
    execute = ToolNode._execute_tool_async

    async def fail_after_one(self, request, *rest):
        answer = await execute(self, request, *rest)
        if request.tool_call["args"] == one:
            raise ValueError("no answer")
        return answer

    monkeypatch.setattr(ToolNode, "_execute_tool_async", fail_after_one)
    model = make_model(
        script=[ask(("timed_wait", one, "c1"), ("timed_wait", late, "c2"))]
    )
    events: list[ToolCallEvent] = []
    conversation = ServicingAgent(model, toolkit).start_conversation(
        on_tool_call=events.append
    )
    result = await conversation.send("go")
    assert result.stop_reason == "model_error"
    assert events == [
        ToolCallEvent(1, 0, "timed.wait", one, "waited one", False, None),
        ToolCallEvent(1, 1, "timed.wait", late, "", True, result.error),
    ]
    assert (await conversation.send("again")).text == "done"
    assert_every_call_answered(model.seen[-1])


async def test_cancelled_turn_is_recorded_and_closes(timed_toolkit, make_model):
    toolkit, _ = timed_toolkit
    fast = {"seconds": 0, "label": "fast"}
    slow = {"seconds": 5, "label": "slow"}
    model = make_model(
        script=[ask(("timed_wait", slow, "c1"), ("timed_wait", fast, "c2"))]
    )
    events: list[ToolCallEvent] = []
    conversation = ServicingAgent(model, toolkit).start_conversation(
        on_tool_call=events.append
    )
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(conversation.send("go"), 1)
    assert events == [
        ToolCallEvent(1, 0, "timed.wait", slow, "", True, "CancelledError"),
        ToolCallEvent(1, 1, "timed.wait", fast, "waited fast", False, None),
    ]
    with pytest.raises(RuntimeError, match="closed"):
        await conversation.send("again")


async def test_hook_error_does_not_hide_a_cancellation(timed_toolkit, make_model):
    toolkit, _ = timed_toolkit
    error = RuntimeError("x")

    def hook(_event):
        raise error

    slow = ask(("timed_wait", {"seconds": 5, "label": "slow"}, "c1"))
    agent = ServicingAgent(make_model(default=slow), toolkit)

    conversation = agent.start_conversation(on_tool_call=hook)
    turn = asyncio.create_task(conversation.send("go"))
    await asyncio.sleep(0.5)
    turn.cancel()
    with pytest.raises(asyncio.CancelledError) as caught:
        await turn
    assert caught.value.__cause__ is error  # not lost
    assert turn.cancelled()
    with pytest.raises(RuntimeError, match="closed"):
        await conversation.send("again")

    conversation = agent.start_conversation(on_tool_call=hook)
    with pytest.raises(TimeoutError):  # a caller's timeout still works
        async with asyncio.timeout(0.5):
            await conversation.send("go")


async def test_malformed_tool_calls_do_not_stay_in_history(toolkit, make_model):
    bad = {"name": "big", "args": "{oops", "id": "bad", "error": None}
    model = make_model(
        script=[
            ask(("big", {}, "c1"), invalid_tool_calls=[bad]),
            AIMessage(content="Let me look.", invalid_tool_calls=[bad]),
            AIMessage(content="", invalid_tool_calls=[bad]),
        ]
    )
    conversation = ServicingAgent(model, toolkit).start_conversation()
    await conversation.send("one")
    await conversation.send("two")
    await conversation.send("three")
    assert_every_call_answered(model.seen[-1])
    assert [m.type for m in model.seen[-1]] == [
        "system",
        "human",
        "ai",
        "tool",
        "ai",
        "human",
        "human",
    ]


async def test_step_cap_is_per_turn(toolkit, make_model):
    model = make_model(
        script=[
            ask(("big", {}, "c1")),
            ask(("big", {}, "c2")),
            ask(("big", {}, "c3")),
            AIMessage(content="Finished."),
        ]
    )
    events: list[ToolCallEvent] = []
    conversation = ServicingAgent(model, toolkit, max_steps=2).start_conversation(
        on_tool_call=events.append
    )
    capped = await conversation.send("one")
    assert (capped.stop_reason, capped.steps, capped.error) == ("step_cap", 2, None)
    assert capped.tool_calls == [ToolCallRecord("big", True)]
    assert "need more steps" not in capped.text
    normal = await conversation.send("two")
    assert (normal.stop_reason, normal.steps, normal.text) == ("final", 2, "Finished.")
    assert_every_call_answered(model.seen[-1])
    assert "need more steps" not in repr(model.seen[-1])
    # The capped step's request was never executed, so it has no record.
    assert [e.step for e in events] == [1, 3]


async def test_two_conversations_do_not_mix(timed_toolkit, make_model):
    toolkit, _ = timed_toolkit

    def reply(messages):
        label = next(m.content for m in messages if isinstance(m, HumanMessage))
        turn = sum(isinstance(m, HumanMessage) for m in messages)
        if isinstance(messages[-1], ToolMessage):
            return AIMessage(content=f"{label}{turn} done")
        seconds = 0.2 if label == "a" else 0.05
        args = {"seconds": seconds, "label": f"{label}{turn}"}
        calls = [("timed_wait", args, "same-id")]
        if label == "b":
            calls.append(("timed_wait", {**args, "seconds": 0}, "other-id"))
        return ask(*calls)

    model = make_model(default=reply)
    agent = ServicingAgent(model, toolkit)
    events: dict[str, list[ToolCallEvent]] = {"a": [], "b": []}

    async def talk(label):
        conversation = agent.start_conversation(on_tool_call=events[label].append)
        return [await conversation.send(label), await conversation.send("more")]

    a, b = await asyncio.gather(talk("a"), talk("b"))
    assert [r.text for r in a] == ["a1 done", "a2 done"]
    assert [r.text for r in b] == ["b1 done", "b2 done"]
    assert [len(r.tool_calls) for r in a] == [1, 1]
    assert [len(r.tool_calls) for r in b] == [2, 2]
    assert [(e.step, e.result_text) for e in events["a"]] == [
        (1, "waited a1"),
        (3, "waited a2"),
    ]
    assert [(e.step, e.position, e.result_text) for e in events["b"]] == [
        (1, 0, "waited b1"),
        (1, 1, "waited b1"),
        (3, 0, "waited b2"),
        (3, 1, "waited b2"),
    ]
    for seen in model.seen:
        labels = {m.content for m in seen if isinstance(m, HumanMessage)}
        assert not {"a", "b"} <= labels


def usage(tokens_in, tokens_out):
    return {
        "input_tokens": tokens_in,
        "output_tokens": tokens_out,
        "total_tokens": tokens_in + tokens_out,
    }


async def test_usage_is_summed_per_turn(toolkit, make_model):
    model = make_model(
        script=[
            ask(("big", {}, "c1"), usage_metadata=usage(10, 2)),
            # The capped message is swapped for a placeholder but was paid for.
            ask(("big", {}, "c2"), usage_metadata=usage(20, 3)),
            AIMessage(content="ok", usage_metadata=usage(5, 1)),
            AIMessage(content="ok"),
        ]
    )
    conversation = ServicingAgent(model, toolkit, max_steps=2).start_conversation()
    assert (await conversation.send("one")).usage == TokenUsage(30, 5)
    assert (await conversation.send("two")).usage == TokenUsage(5, 1)
    assert (await conversation.send("three")).usage is None


async def test_send_after_close_raises(toolkit, make_model):
    model = make_model()
    agent = ServicingAgent(model, toolkit)
    conversation = agent.start_conversation()
    await conversation.close()
    await conversation.close()  # idempotent
    with pytest.raises(RuntimeError, match="closed"):
        await conversation.send("Hello")
    assert model.seen == []
    # The toolkit stays open for its owner.
    model.script = [ask(("big", {}, "c1"))]
    result = await agent.start_conversation().send("Hello")
    assert result.tool_calls == [ToolCallRecord("big", True)]


async def test_overlapping_sends_raise(timed_toolkit, make_model):
    toolkit, _ = timed_toolkit
    model = make_model(
        script=[ask(("timed_wait", {"seconds": 0.3, "label": "x"}, "c1"))]
    )
    conversation = ServicingAgent(model, toolkit).start_conversation()
    first = asyncio.create_task(conversation.send("one"))
    await asyncio.sleep(0.1)
    with pytest.raises(RuntimeError, match="already"):
        await conversation.send("two")
    assert (await first).text == "done"  # the running turn is unharmed
    assert (await conversation.send("three")).text == "done"
    assert "two" not in [m.content for m in model.seen[-1]]


async def test_no_arguments_kept_without_a_hook(toolkit, make_model, monkeypatch):
    collected = []
    monkeypatch.setattr(mcp_tools, "RawOutcome", lambda **kw: collected.append(kw))
    args = {"member_id": "M-900001", "body": "secret-argument-value"}
    model = make_model(script=[ask(("comms_send_message", args, "c1"))])
    result = await ServicingAgent(model, toolkit).start_conversation().send("go")
    assert result.tool_calls == [ToolCallRecord("comms.send_message", True)]
    assert collected == []  # not even for the length of the turn
    dumped = repr(toolkit.calls) + repr(vars(toolkit)) + repr(result)
    for private in ("secret-argument-value", "M-900001", "queued for"):
        assert private not in dumped
