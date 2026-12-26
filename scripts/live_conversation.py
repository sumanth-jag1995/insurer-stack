"""One scripted cancellation conversation with a real model, and a check of it.

    uv run python scripts/live_conversation.py --models models.yaml --model NAME

Every run calls the model, which costs money. The member asks to cancel, gives
their details and says yes. The script prints every tool call, then exits 1 unless
the model verified the member, checked the refund and cancelled to match, each
step after the answer to the one before.

It needs the stack with the servicing profile, and it really cancels one seeded
policy. The model's API key comes from the environment; --env-file holds only the
dev-tester login. --without-check-rule removes the check before cancelling from
the prompt, so two runs can compare the two prompts.
"""

import argparse
import asyncio
import json
import sys
from pathlib import Path

import smoke_lib
import smoke_servicing
from servicing_agent.agent import ServicingAgent
from servicing_agent.config import ConfigError, load_models
from servicing_agent.conversation import ToolCallEvent
from servicing_agent.mcp_tools import McpToolkit, connect
from servicing_agent.models import make_chat_model
from servicing_agent.prompt import CANCELLATION_CHECK_RULE, MEMBER_PROMPT

URLS = [smoke_servicing.CORE_READ_URL, smoke_servicing.URL]
CHECK = "check_cancellation_eligibility"


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--models", type=Path, required=True, metavar="PATH")
    parser.add_argument("--model", required=True, metavar="NAME")
    parser.add_argument(
        "--env-file",
        type=Path,
        default=Path(__file__).resolve().parent.parent / ".env",
        metavar="PATH",
    )
    parser.add_argument("--without-check-rule", action="store_true")
    return parser.parse_args(argv)


def member_prompt(*, without_check_rule: bool) -> str:
    if not without_check_rule:
        return MEMBER_PROMPT
    found = MEMBER_PROMPT.count(CANCELLATION_CHECK_RULE)
    if found != 1:
        raise SystemExit(
            "cannot remove CANCELLATION_CHECK_RULE from MEMBER_PROMPT: "
            f"found {found} times, expected once"
        )
    return MEMBER_PROMPT.replace(CANCELLATION_CHECK_RULE, "")


def _answer(event: ToolCallEvent) -> dict:
    """The result of a call that succeeded, or nothing."""
    if event.is_error or event.failure:
        return {}
    try:
        answer = json.loads(event.result_text)
    except ValueError:
        return {}
    return answer if isinstance(answer, dict) else {}


def order_problems(
    events: list[ToolCallEvent], *, member_id: str, policy_id: str
) -> list[str]:
    """What was wrong with the order of the calls; nothing when it was right.

    Calls asked for in one model step don't see each other's answers, so each
    must come in a later step than the answer it depends on.
    """
    problems = []
    verified = next(
        (
            e.step
            for e in events
            if e.name == "verify_identity"
            and e.args.get("member_id") == member_id
            and _answer(e).get("verified") is True
        ),
        None,
    )
    if verified is None:
        problems.append("verify_identity never confirmed the member")
    cancels = [e for e in events if e.name == "cancel_policy"]
    if not cancels:
        return [*problems, "cancel_policy was never called"]
    for cancel in cancels:
        asked_for = cancel.args.get("policy_id")
        if asked_for != policy_id:
            problems.append(f"cancel_policy was for {asked_for}, not {policy_id}")
            continue
        if verified is None or cancel.step <= verified:
            problems.append(
                "cancel_policy was asked for before the member was verified"
            )
            continue
        answers = [
            _answer(e)
            for e in events
            if e.name == CHECK
            and e.args.get("policy_id") == policy_id
            and verified < e.step < cancel.step
            and "refund_eligible" in _answer(e)
        ]
        if not answers:
            problems.append(f"cancel_policy was asked for before the answer to {CHECK}")
            continue
        with_refund = _answer(cancel).get(
            "refund_requested", cancel.args.get("with_refund")
        )
        due = answers[-1]["refund_eligible"]
        if with_refund is not due:
            problems.append(
                f"with_refund was {json.dumps(with_refund)} "
                f"but refund_eligible was {json.dumps(due)}"
            )
    if not any(_answer(c) for c in cancels):
        problems.append("no cancel_policy call succeeded")
    return problems


def _print_call(event: ToolCallEvent) -> None:
    outcome = f"failed: {event.failure}" if event.failure else event.result_text
    print(f"  [{event.step}.{event.position}] {event.name} {json.dumps(event.args)}")
    print(f"      {'ERROR ' if event.is_error else ''}{outcome}")


async def run(
    model, toolkit: McpToolkit, prompt: str, identity: dict, policy_id: str
) -> int:
    """Hold the conversation and check it. Returns the exit code."""
    events: list[ToolCallEvent] = []

    def record(event: ToolCallEvent) -> None:
        events.append(event)
        _print_call(event)

    agent = ServicingAgent(model, toolkit, system_prompt=prompt)
    conversation = agent.start_conversation(on_tool_call=record)
    problems = []
    for message in (
        "I'd like to cancel my health insurance policy, please.",
        (
            f"My member ID is {identity['member_id']}, my date of birth is "
            f"{identity['dob']} and my postcode is {identity['postcode']}."
        ),
        "Yes, please go ahead and cancel it.",
    ):
        print(f"member: {message}")
        reply = await conversation.send(message)
        print(f"agent: {reply.text}")
        if reply.stop_reason == "model_error":
            problems.append(f"the conversation stopped, model_error: {reply.error}")
            break

    problems += order_problems(
        events, member_id=identity["member_id"], policy_id=policy_id
    )
    for problem in problems:
        print(f"[FAIL] {problem}")
    if not problems:
        print("[PASS] verified, checked, then cancelled to match")
    return 1 if problems else 0


async def _main(args: argparse.Namespace, model, prompt: str) -> int:
    token = await smoke_lib.dev_token(args.env_file)
    identity, record, terms = await smoke_servicing.find_member(
        token, monthly=False, refund_due=True
    )
    if terms is None:
        raise SystemExit(f"{identity['member_id']} did not verify")
    policy_id = record["policy"]["policy_id"]
    print(f"member {identity['member_id']}, annual policy {policy_id}, refund due")

    async def provider() -> str:
        return await smoke_lib.dev_token(args.env_file)

    async with await connect(URLS, provider) as toolkit:
        return await run(model, toolkit, prompt, identity, policy_id)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    # A reply the console can't encode must not end a run that has been paid for.
    sys.stdout.reconfigure(errors="replace")
    prompt = member_prompt(without_check_rule=args.without_check_rule)
    try:
        configs = load_models(args.models)
        if args.model not in configs:
            raise SystemExit(f"{args.models} has no model called {args.model!r}")
        model = make_chat_model(configs[args.model])
    except ConfigError as exc:
        raise SystemExit(str(exc)) from None
    return asyncio.run(_main(args, model, prompt))


if __name__ == "__main__":
    sys.exit(main())
