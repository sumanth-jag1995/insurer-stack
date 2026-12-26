"""A plain, bounded ReAct servicing agent over an MCP toolkit.

The agent keeps no record of tool arguments or results. An episode trace holds
the model's final text, the number of model calls, the names of the tools that
were called, why the episode stopped, an error *type* (never a message) and
the provider's coarse ``finish_reason`` label for the last model response
(e.g. "stop", "length", "tool_calls"; never content). A conversation
(:mod:`servicing_agent.conversation`) keeps its messages as history.
"""

from __future__ import annotations

import warnings
from collections.abc import Callable
from dataclasses import dataclass
from functools import cached_property
from typing import TYPE_CHECKING, Any, Literal

from langchain_core.callbacks import AsyncCallbackHandler
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import LLMResult
from langgraph.errors import GraphRecursionError

from servicing_agent.mcp_tools import McpToolkit, ToolCallRecord
from servicing_agent.prompt import SYSTEM_PROMPT

if TYPE_CHECKING:
    from servicing_agent.conversation import Conversation, ToolCallHook

StopReason = Literal["final", "step_cap", "model_error"]


@dataclass(frozen=True)
class EpisodeTrace:
    final_text: str
    steps: int
    tool_calls: list[ToolCallRecord]
    stop_reason: StopReason
    error: str | None
    finish_reason: str | None = None


FINISH_REASON_MAX = 32
_FINISH_KEYS = ("finish_reason", "stop_reason")  # OpenAI-style, Bedrock/Anthropic


def finish_reason_of(message: AIMessage | None) -> str | None:
    """The provider's finish label from response metadata: a short string only."""
    if message is None:
        return None
    metadata = getattr(message, "response_metadata", None) or {}
    for key in _FINISH_KEYS:
        value = metadata.get(key)
        if isinstance(value, str) and value:
            return value[:FINISH_REASON_MAX]
    return None


def error_label(exc: BaseException) -> str:
    """Exception type name plus an HTTP status when the exception carries one."""
    status = getattr(exc, "status_code", None)
    if not isinstance(status, int):
        status = getattr(getattr(exc, "response", None), "status_code", None)
    if isinstance(status, int):
        return f"{type(exc).__name__} (HTTP {status})"
    return type(exc).__name__


def _text(message: Any) -> str:
    content = getattr(message, "content", "")
    if isinstance(content, str):
        return content
    parts: list[str] = []
    for block in content:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, dict) and block.get("type") == "text":
            parts.append(str(block.get("text", "")))
    return "".join(parts)


class _ModelCalls(AsyncCallbackHandler):
    """Counts model calls and keeps the latest response (in memory only), so
    the trace reports the model's own last message even when LangGraph swaps
    in its "need more steps" placeholder at the step cap."""

    def __init__(self) -> None:
        self.started = 0
        self.last: AIMessage | None = None

    async def on_chat_model_start(self, *args: Any, **kwargs: Any) -> None:
        self.started += 1

    async def on_llm_end(self, response: LLMResult, **kwargs: Any) -> None:
        for generations in response.generations:
            for gen in generations:
                message = getattr(gen, "message", None)
                if isinstance(message, AIMessage):
                    self.last = message


class ServicingAgent:
    """A bounded ReAct agent over an MCP toolkit.

    Use one toolkit per episode (or run episodes on a toolkit strictly one
    after another): a run's ``tool_calls`` are the toolkit records made since
    the run started, so concurrent runs on one toolkit would mix them.

    ``steps`` counts model calls *started*, including one that raised (a
    model error on the first call gives ``steps == 1``). Unexpected tool-side
    exceptions are returned to the model as error tool messages, so they do
    not end the episode.
    """

    def __init__(
        self,
        chat_model: BaseChatModel,
        toolkit: McpToolkit,
        *,
        max_steps: int = 15,
        system_prompt: str = SYSTEM_PROMPT,
    ) -> None:
        if max_steps < 1:
            raise ValueError("max_steps must be at least 1")
        self._chat_model = chat_model
        self._toolkit = toolkit
        self._max_steps = max_steps
        self._system_prompt = system_prompt
        self._graph = self._build_graph(chat_model)

    def _build_graph(self, model: BaseChatModel | Callable[..., Any]) -> Any:
        from langgraph.prebuilt import ToolNode, create_react_agent

        with warnings.catch_warnings():
            # create_react_agent is deprecated in favour of langchain.agents,
            # which this package does not depend on.
            warnings.filterwarnings(
                "ignore", message=r".*create_react_agent has been moved.*"
            )
            return create_react_agent(
                model,
                ToolNode(self._toolkit.tools, handle_tool_errors=True),
                prompt=self._system_prompt,
            )

    @cached_property
    def _conversation_graph(self) -> Any:
        """The graph of :meth:`run`, except that every tool call of a model
        message has its own ID before LangGraph sees the message."""
        from servicing_agent.conversation import UniqueCallIds  # it imports us

        tools = self._toolkit.tools
        model = self._chat_model.bind_tools(tools) if tools else self._chat_model
        step = model | UniqueCallIds()
        # A function, because LangGraph can't bind tools to a sequence itself.
        return self._build_graph(lambda _state, _runtime: step)

    def start_conversation(
        self, *, on_tool_call: ToolCallHook | None = None
    ) -> Conversation:
        """A new conversation with its own history. ``on_tool_call`` receives
        every tool call with its arguments and raw result. Conversations may
        run at the same time on one toolkit, unlike :meth:`run`."""
        from servicing_agent.conversation import Conversation  # it imports us

        return Conversation(
            self._conversation_graph,
            self._toolkit,
            max_steps=self._max_steps,
            on_tool_call=on_tool_call,
        )

    async def run(self, task_prompt: str) -> EpisodeTrace:
        calls_before = self._toolkit.call_count
        counter = _ModelCalls()
        # One model call and one tool step per superstep pair: a limit of
        # 2 * max_steps allows exactly max_steps model calls (LangGraph's
        # remaining-steps guard then ends the run instead of calling tools).
        config: dict[str, Any] = {
            "recursion_limit": 2 * self._max_steps,
            "callbacks": [counter],
        }
        stop_reason: StopReason = "final"
        error: str | None = None
        try:
            await self._graph.ainvoke(
                {"messages": [("user", task_prompt)]}, config=config
            )
        except GraphRecursionError:
            stop_reason = "step_cap"
        except Exception as exc:  # noqa: BLE001 - type only; CancelledError passes
            stop_reason = "model_error"
            error = error_label(exc)
        last = counter.last
        if stop_reason == "final" and last is not None and last.tool_calls:
            # The model still wanted tools when the step budget ran out.
            stop_reason = "step_cap"
        return EpisodeTrace(
            final_text=_text(last) if last is not None else "",
            steps=counter.started,
            tool_calls=self._toolkit.calls[calls_before:],
            stop_reason=stop_reason,
            error=error,
            finish_reason=finish_reason_of(last),
        )
