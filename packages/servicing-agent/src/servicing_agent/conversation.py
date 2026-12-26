"""Conversations with the servicing agent, one user message at a time.

A conversation keeps its message history between turns. A caller may pass a
tool-call hook that receives one :class:`ToolCallEvent` for every call the
model asked for and the agent dispatched, in the order the model asked for
them, before the next model call starts. Without a hook no argument or result
is kept outside the history itself.
"""

from __future__ import annotations

import copy
import json
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import aclosing
from dataclasses import dataclass, field
from typing import Any

from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    ToolCall,
    ToolMessage,
)
from langchain_core.outputs import LLMResult
from langchain_core.runnables import Runnable, RunnableConfig
from langgraph.errors import GraphRecursionError

from servicing_agent.agent import StopReason, _ModelCalls, _text, error_label
from servicing_agent.mcp_tools import (
    TURN_SINK,
    McpToolkit,
    RawOutcome,
    ToolCallRecord,
    TurnSink,
)


@dataclass(frozen=True)
class ToolCallEvent:
    step: int  # model step in the conversation, from 1; never restarts
    position: int  # requested order within the step, from 0
    name: str  # real MCP name; the model's own name if no such tool exists
    args: dict[str, Any]
    result_text: str  # raw: no "Tool error: " prefix, never cut
    is_error: bool
    failure: str | None  # exception type when the call never got a result


@dataclass(frozen=True)
class TokenUsage:
    input_tokens: int
    output_tokens: int


@dataclass(frozen=True)
class TurnResult:
    """``text``, ``steps``, ``stop_reason``, ``error`` and ``tool_calls`` mean
    what they mean in an ``EpisodeTrace``, for this turn only."""

    text: str
    stop_reason: StopReason
    error: str | None
    steps: int
    tool_calls: list[ToolCallRecord]
    usage: TokenUsage | None  # None: the provider reported none


ToolCallHook = Callable[[ToolCallEvent], None]


class _TurnModelCalls(_ModelCalls):
    """Also sums token usage. It is read here, not from the graph's messages,
    because the step-cap placeholder replaces a message that was paid for."""

    def __init__(self) -> None:
        super().__init__()
        self.usage: TokenUsage | None = None

    async def on_llm_end(self, response: LLMResult, **kwargs: Any) -> None:
        await super().on_llm_end(response, **kwargs)
        for generations in response.generations:
            for gen in generations:
                used = getattr(getattr(gen, "message", None), "usage_metadata", None)
                if used:
                    total = self.usage or TokenUsage(0, 0)
                    self.usage = TokenUsage(
                        total.input_tokens + used["input_tokens"],
                        total.output_tokens + used["output_tokens"],
                    )


@dataclass
class _Step:
    """One model message's tool calls and the answers received so far."""

    number: int
    calls: list[ToolCall]
    answers: list[ToolMessage] = field(default_factory=list)

    def ordered_answers(self) -> list[ToolMessage | None]:
        """The answers in requested order (they arrive in finishing order)."""
        by_id = {answer.tool_call_id: answer for answer in self.answers}
        return [by_id.get(call["id"]) for call in self.calls]


# Content blocks that repeat a tool call, and where each keeps the call's ID.
# Providers are sent these blocks back, so they must agree with ``tool_calls``.
_CALL_ID_KEYS = {
    "tool_use": "id",
    "tool_call": "id",
    "invalid_tool_call": "id",
    "function_call": "call_id",
    "custom_tool_call": "call_id",
}


class UniqueCallIds(Runnable[AIMessage, AIMessage]):
    """Follows the model. A plain Runnable, so it adds no span to a trace."""

    def invoke(
        self, input: AIMessage, config: RunnableConfig | None = None, **kwargs: Any
    ) -> AIMessage:
        return _with_unique_call_ids(input)

    async def ainvoke(
        self, input: AIMessage, config: RunnableConfig | None = None, **kwargs: Any
    ) -> AIMessage:
        return _with_unique_call_ids(input)


def _with_unique_call_ids(message: AIMessage) -> AIMessage:
    """The message with a new ID for each tool call that has none or repeats an
    earlier one's. The other IDs stay, and so does a message with nothing to fix.

    Answers are matched to calls by ID, here and by providers. Malformed calls
    count too, because their content blocks are later removed by ID.
    """
    calls = [*message.tool_calls, *message.invalid_tool_calls]
    taken = {call["id"] for call in calls if call["id"]}
    if len(taken) == len(calls):
        return message
    used: set[str] = set()
    fixed: list[Any] = []
    for call in calls:
        call_id = call["id"]
        if not call_id or call_id in used:
            call_id = _new_call_id(taken)
        used.add(call_id)
        fixed.append({**call, "id": call_id})
    content = message.content
    if isinstance(content, list):
        left = list(zip(calls, fixed, strict=True))
        content = [_with_call_id(block, left) for block in content]
    valid = len(message.tool_calls)
    return message.model_copy(
        update={
            "content": content,
            "tool_calls": fixed[:valid],
            "invalid_tool_calls": fixed[valid:],
        }
    )


def _new_call_id(taken: set[str]) -> str:
    """An ID that isn't in ``taken``, which it joins. Nine letters and digits
    suit every provider: Mistral accepts nothing else."""
    while (call_id := uuid.uuid4().hex[:9]) in taken:
        pass
    taken.add(call_id)
    return call_id


def _with_call_id(block: Any, left: list[tuple[Any, Any]]) -> Any:
    """The content block with the new ID of the call it repeats, which is
    removed from ``left``: pairs of a call before and after."""
    key = _CALL_ID_KEYS.get(block.get("type")) if isinstance(block, dict) else None
    if key is None:
        return block
    same = [
        pair
        for pair in left
        if (pair[0]["id"] or None, pair[0]["name"])
        == (block.get(key) or None, block.get("name"))
    ]
    if not same:
        return block
    args = _block_args(block)
    pair = next((p for p in same if p[0]["args"] == args), same[0])
    left[:] = [p for p in left if p is not pair]
    return {**block, key: pair[1]["id"]}


def _block_args(block: dict[str, Any]) -> Any:
    """A block's arguments, parsed if they are valid JSON."""
    args = next((block[k] for k in ("input", "args", "arguments") if k in block), None)
    if isinstance(args, str):
        try:
            return json.loads(args, strict=False)
        except ValueError:
            pass
    return args


def _messages(update: dict[str, Any]) -> Iterator[BaseMessage]:
    for node_update in update.values():
        yield from (node_update or {}).get("messages", [])


def _without_malformed_calls(message: BaseMessage) -> BaseMessage | None:
    """The message without tool calls whose arguments could not be parsed.

    Those are never dispatched, so never answered, yet providers are sent them
    again and refuse the whole history. None when nothing else was said.
    """
    if not isinstance(message, AIMessage) or not message.invalid_tool_calls:
        return message
    bad = {call["id"] for call in message.invalid_tool_calls}
    content = message.content
    if isinstance(content, list):
        content = [
            block
            for block in content
            if not (
                isinstance(block, dict)
                and block.get("type") in ("tool_use", "function_call")
                and block.get("call_id", block.get("id")) in bad
            )
        ]
    kept = message.model_copy(update={"content": content, "invalid_tool_calls": []})
    return kept if kept.tool_calls or _text(kept) else None


class Conversation:
    """One member's conversation. Create it with
    :meth:`ServicingAgent.start_conversation`.

    Conversations may run at the same time on one agent and toolkit; the turns
    of one conversation may not overlap. A turn that raises (an error in the
    hook, or cancellation) closes the conversation, since its history would no
    longer match what the tools did.
    """

    def __init__(
        self,
        graph: Any,
        toolkit: McpToolkit,
        *,
        max_steps: int,
        on_tool_call: ToolCallHook | None = None,
    ) -> None:
        self._graph = graph
        self._toolkit = toolkit
        self._max_steps = max_steps
        self._hook = on_tool_call
        self._history: list[BaseMessage] = []
        self._steps = 0
        self._sending = False
        self._closed = False

    async def close(self) -> None:
        """Accept no more messages. The toolkit stays open; the caller owns it."""
        self._closed = True

    async def send(self, user_text: str) -> TurnResult:
        """Run one turn. Model errors are reported in the result; an error
        raised by the hook reaches the caller unchanged, except in a turn that
        was cancelled: there it is the cause of the ``CancelledError``."""
        if self._closed:
            raise RuntimeError("the conversation is closed")
        if self._sending:
            raise RuntimeError("the conversation is already running a turn")
        self._sending = True
        sink = TurnSink(keep_outcomes=self._hook is not None)
        token = TURN_SINK.set(sink)
        try:
            return await self._turn(user_text, sink)
        except BaseException:
            self._closed = True
            raise
        finally:
            TURN_SINK.reset(token)
            self._sending = False

    async def _turn(self, user_text: str, sink: TurnSink) -> TurnResult:
        turn: list[BaseMessage] = [HumanMessage(user_text)]
        counter = _TurnModelCalls()
        # The same step cap as ServicingAgent.run().
        config: dict[str, Any] = {
            "recursion_limit": 2 * self._max_steps,
            "callbacks": [counter],
        }
        model_step = self._steps
        pending: _Step | None = None
        raised: BaseException | None = None
        updates = self._graph.astream(
            {"messages": [*self._history, *turn]}, config=config, stream_mode="updates"
        )
        async with aclosing(updates):
            while True:
                # Only the graph's own errors are caught here, never the hook's.
                try:
                    update = await anext(updates)
                except StopAsyncIteration:
                    break
                except BaseException as exc:  # noqa: BLE001 - sorted out below
                    raised = exc
                    break
                for message in _messages(update):
                    if isinstance(message, AIMessage):
                        model_step += 1
                        turn.append(message)
                        if message.tool_calls:
                            pending = _Step(model_step, message.tool_calls)
                    elif isinstance(message, ToolMessage) and pending is not None:
                        # One update per finished call: wait for all of them.
                        pending.answers.append(message)
                        if len(pending.answers) == len(pending.calls):
                            answers = pending.ordered_answers()
                            self._report(pending, answers, sink.take_outcomes())
                            turn.extend(a for a in answers if a is not None)
                            pending = None

        if raised is not None and pending is not None:
            # The step broke off, but its calls went out and may have acted.
            try:
                self._report(
                    pending,
                    pending.ordered_answers(),
                    sink.take_outcomes(),
                    broke_off=type(raised).__name__,
                )
            except Exception as hook_error:
                if isinstance(raised, Exception):
                    raise
                # A swallowed cancellation would defeat the caller's timeout.
                raise raised from hook_error
        stop_reason: StopReason = "final"
        error: str | None = None
        if isinstance(raised, GraphRecursionError):
            stop_reason = "step_cap"
        elif isinstance(raised, Exception):
            stop_reason = "model_error"
            error = error_label(raised)
        elif raised is not None:
            raise raised  # cancellation
        last = counter.last
        wants_tools = last is not None and bool(last.tool_calls)
        if stop_reason == "final" and wants_tools:
            stop_reason = "step_cap"
        if wants_tools and isinstance(turn[-1], AIMessage):
            # Its calls were not all answered, or it is LangGraph's "need more
            # steps" placeholder for such a message.
            turn.pop()
        self._history += [
            kept for m in turn if (kept := _without_malformed_calls(m)) is not None
        ]
        self._steps += counter.started
        return TurnResult(
            text=_text(last) if last is not None else "",
            stop_reason=stop_reason,
            error=error,
            steps=counter.started,
            tool_calls=list(sink.records),
            usage=counter.usage,
        )

    def _report(
        self,
        step: _Step,
        answers: Sequence[ToolMessage | None],
        outcomes: list[RawOutcome],
        *,
        broke_off: str | None = None,
    ) -> None:
        """Call the hook for every call of a step, in requested order.

        ``outcomes`` holds this step's only, so an ID the model used in an
        earlier step cannot match. Within a step every ID is unique.
        """
        if self._hook is None:
            return
        by_id = {outcome.tool_call_id: outcome for outcome in outcomes}
        for position, (call, answer) in enumerate(
            zip(step.calls, answers, strict=True)
        ):
            name = self._toolkit.display_name(call["name"])
            outcome = by_id.get(call["id"])
            if outcome is not None:
                text, is_error = outcome.text, outcome.is_error
                failure = outcome.failure
            elif answer is not None:
                # Answered without reaching the server: an unknown tool.
                text, is_error = _text(answer), answer.status == "error"
                failure = None
            else:
                text, is_error, failure = "", True, broke_off
            self._hook(
                ToolCallEvent(
                    step=step.number,
                    position=position,
                    name=name,
                    args=copy.deepcopy(call["args"]),
                    result_text=text,
                    is_error=is_error,
                    failure=failure,
                )
            )
