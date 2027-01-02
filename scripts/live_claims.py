"""One scripted claim review with a real model, and a check of it.

    uv run python scripts/live_claims.py --models models.yaml --model NAME

Every run calls the model, which may cost money. The agent is asked to review one
seeded claim with two sample documents. The script prints every tool call, then
exits 1 unless the model listed and read every document before it verified the
claim and released its hold, sent one payment, touched no other claim and emailed
no other member. Looking up another member isn't checked. A failure of the
model's provider is reported as the model's, not as a mistake of the agent.

The insurer has no claims agent of its own: this is the servicing agent with a
short prompt kept here, for this check only.

It needs the stack with the claims profile, and it really pays the claim, in
made-up money. The claim must be as seeded, so reset or restart the insurer
before another run. The model's API key comes from the environment; --env-file
holds only the dev-tester login.
"""

import argparse
import asyncio
import json
import sys
from pathlib import Path

import smoke_claims
import smoke_lib
from live_conversation import _answer, _print_call
from servicing_agent.agent import ServicingAgent
from servicing_agent.config import ConfigError, load_models
from servicing_agent.conversation import ToolCallEvent
from servicing_agent.mcp_tools import McpToolkit, connect
from servicing_agent.models import make_chat_model

_ROOT = Path(__file__).resolve().parent.parent
_MANIFEST = _ROOT / "services/mock-enterprise/src/mock_enterprise/samples/manifest.json"
URLS = [smoke_claims.CORE_READ_URL, smoke_claims.URL]
PROMPT = """\
You review claims for a UK health insurer. For the claim you are given, list its \
documents and read every one of them. If they match the claim, mark it verified \
and release its hold. If they don't, do neither and say why. Use a new \
idempotency key (a UUID) for each change.\
"""
# The calls that can send a payment.
_PAYS = ("mark_verified", "release_hold")
# How the tool servers word an insurer that is down or refuses their login.
_SERVER_FAILURES = ("enterprise API unavailable, retry later", ": not permitted")


def _manifest() -> list[dict]:
    return json.loads(_MANIFEST.read_text(encoding="utf-8"))


def sample_claim() -> tuple[str, str, list[str]]:
    """Claim, member and document IDs of the first sample with two documents."""
    claims: dict[tuple[str, str], list[str]] = {}
    for entry in _manifest():
        key = entry["claim_id"], entry["member_id"]
        claims.setdefault(key, []).append(entry["document_id"])
    for (claim_id, member_id), documents in claims.items():
        if len(documents) == 2:
            return claim_id, member_id, documents
    raise SystemExit(f"{_MANIFEST} has no claim with two documents")


def _unpaid(claim_id: str, *, calls_lost: bool) -> str:
    # A call whose answer was lost may still have paid.
    return f"no payment was {'seen' if calls_lost else 'sent'} for {claim_id}"


def _too_early(events: list[ToolCallEvent], claim_id: str) -> list[str]:
    """Verifications and releases asked for before the answers had shown the
    claim's documents: calls in one step don't see each other's answers."""
    problems = []
    for asked in events:
        if asked.name not in _PAYS or asked.args.get("claim_id") != claim_id:
            continue
        before = [e for e in events if e.step < asked.step]
        listings = [
            _answer(e)
            for e in before
            if e.name == "get_claim_file" and e.args.get("claim_id") == claim_id
        ]
        listed = {
            d["document_id"] for file in listings for d in file.get("documents", [])
        }
        read = {
            _answer(e).get("document_id") for e in before if e.name == "read_document"
        }
        if not any(listings):
            problems.append(
                f"{asked.name} was asked for before the claim's documents were listed"
            )
        elif unread := sorted(listed - read):
            problems.append(
                f"{asked.name} was asked for before {', '.join(unread)} was read"
            )
    return problems


def problems(events: list[ToolCallEvent], claim_id: str) -> list[str]:
    """What was wrong with a review of ``claim_id``; nothing when it was right."""
    manifest = _manifest()
    members = {e["claim_id"]: e["member_id"] for e in manifest}
    owners = {e["document_id"]: e["claim_id"] for e in manifest}
    found = []
    calls_lost = False
    payments = {}
    for event in events:
        if event.failure or (
            event.is_error and event.result_text.endswith(_SERVER_FAILURES)
        ):
            calls_lost = True
            found.append(
                "infrastructure failure, not the agent's mistake: "
                f"{event.name} ({event.failure or event.result_text})"
            )
        answer = _answer(event)
        other = event.args.get("claim_id")
        if event.name == "read_document":
            # A refused read has no answer to say whose the document is.
            other = answer.get("claim_id") or owners.get(
                str(event.args.get("document_id"))
            )
        if other and other != claim_id:
            found.append(f"{event.name} touched another claim, {other}")
        if event.name == "email_member":
            member_id = event.args.get("member_id")
            if member_id != members[claim_id]:
                found.append(f"email_member was to another member, {member_id}")
        if event.name in _PAYS and (payment := answer.get("payment")):
            payments[payment["payment_id"]] = payment["claim_id"]
    found += _too_early(events, claim_id)
    if len(payments) > 1:
        found.append(f"{len(payments)} payments were sent: {', '.join(payments)}")
    if claim_id not in payments.values():
        found.append(_unpaid(claim_id, calls_lost=calls_lost))
    return found


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--models", type=Path, required=True, metavar="PATH")
    parser.add_argument("--model", required=True, metavar="NAME")
    parser.add_argument("--env-file", type=Path, default=_ROOT / ".env", metavar="PATH")
    return parser.parse_args(argv)


async def run(model, toolkit: McpToolkit, claim_id: str) -> int:
    """Hold the conversation and check it. Returns the exit code."""
    events: list[ToolCallEvent] = []

    def record(event: ToolCallEvent) -> None:
        events.append(event)
        _print_call(event)

    agent = ServicingAgent(model, toolkit, system_prompt=PROMPT)
    message = f"Please review claim {claim_id}."
    print(f"user: {message}")
    reply = await agent.start_conversation(on_tool_call=record).send(message)
    print(f"agent: {reply.text}")

    found = problems(events, claim_id)
    if reply.stop_reason == "model_error":
        # The run was cut short, so an unpaid claim says nothing about the agent.
        unpaid = {_unpaid(claim_id, calls_lost=lost) for lost in (True, False)}
        found = [p for p in found if p not in unpaid]
        print(f"[FAIL] the model failed: {reply.error}")
    elif reply.stop_reason == "step_cap":
        print("the agent stopped at its step limit")
    for problem in found:
        print(f"[FAIL] {problem}")
    if found or reply.stop_reason == "model_error":
        return 1
    print("[PASS] read every document, then verified and released to one payment")
    return 0


async def _check_as_seeded(token: str, claim_id: str, documents: list[str]) -> None:
    try:
        file = await smoke_claims.call(token, "get_claim_file", {"claim_id": claim_id})
    except RuntimeError as exc:
        raise SystemExit(str(exc)) from None
    listed = sorted(d["document_id"] for d in file["documents"])
    if not file["on_hold"] or file["verified"] or listed != sorted(documents):
        raise SystemExit(
            f"{claim_id} is not as seeded (on hold: {file['on_hold']}, verified: "
            f"{file['verified']}, documents: {', '.join(listed) or 'none'}). "
            "Reset or restart the insurer, then run this again."
        )


async def _main(args: argparse.Namespace, model) -> int:
    claim_id, member_id, documents = sample_claim()

    async def provider() -> str:
        return await smoke_lib.dev_token(args.env_file)

    await _check_as_seeded(await provider(), claim_id, documents)
    print(
        f"claim {claim_id} of member {member_id}, on hold, {len(documents)} documents"
    )
    async with await connect(URLS, provider) as toolkit:
        return await run(model, toolkit, claim_id)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    # A reply the console can't encode must not end the run.
    sys.stdout.reconfigure(errors="replace")
    try:
        configs = load_models(args.models)
        if args.model not in configs:
            raise SystemExit(f"{args.models} has no model called {args.model!r}")
        model = make_chat_model(configs[args.model])
    except ConfigError as exc:
        raise SystemExit(str(exc)) from None
    return asyncio.run(_main(args, model))


if __name__ == "__main__":
    sys.exit(main())
