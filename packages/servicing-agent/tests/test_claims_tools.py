"""The agent with tools shaped like the claims-processing server's six.

Stand-ins under the real names, on a local server. No agent code is specific to
them: this shows the conversation and its hook carry them through unchanged.
"""

import json

import pytest
from langchain_core.messages import AIMessage
from mcp.server.fastmcp import FastMCP
from servicing_agent.agent import ServicingAgent
from servicing_agent.conversation import ToolCallEvent
from servicing_agent.mcp_tools import connect

CLAIM = "C-000001"
DOCUMENT = "DOC-000001"
KEY = "00000000-0000-4000-8000-000000000001"
NAMES = [
    "get_claim_file",
    "read_document",
    "place_hold",
    "release_hold",
    "mark_verified",
    "email_member",
]
PAYMENT = {"payment_id": "PAY-1", "claim_id": CLAIM, "amount_pence": 100}
ANSWERS = {
    "get_claim_file": {
        "claim_id": CLAIM,
        "on_hold": True,
        "documents": [{"document_id": DOCUMENT}],
    },
    # Longer than the model is shown of a result, so a cut would be visible.
    "read_document": {"claim_id": CLAIM, "text": "INVOICE " * 2000},
    "mark_verified": {"claim_id": CLAIM, "payment": None},
    "release_hold": {"claim_id": CLAIM, "payment": PAYMENT},
}
CALLS = [
    ("get_claim_file", {"claim_id": CLAIM}),
    ("read_document", {"document_id": DOCUMENT}),
    ("mark_verified", {"claim_id": CLAIM, "idempotency_key": KEY}),
    ("release_hold", {"claim_id": CLAIM, "idempotency_key": KEY}),
]


def claims_server() -> FastMCP:
    server = FastMCP("claims-processing")

    @server.tool()
    def get_claim_file(claim_id: str) -> dict:
        return ANSWERS["get_claim_file"]

    @server.tool()
    def read_document(document_id: str) -> dict:
        return ANSWERS["read_document"]

    @server.tool()
    def place_hold(claim_id: str, reason: str, idempotency_key: str) -> dict:
        return {}

    @server.tool()
    def release_hold(claim_id: str, idempotency_key: str) -> dict:
        return ANSWERS["release_hold"]

    @server.tool()
    def mark_verified(claim_id: str, idempotency_key: str) -> dict:
        return ANSWERS["mark_verified"]

    @server.tool()
    def email_member(
        member_id: str, subject: str, body: str, idempotency_key: str
    ) -> dict:
        return {}

    return server


@pytest.fixture
async def toolkit(serve):
    url, _ = await serve(claims_server())
    tk = await connect(url, None)
    yield tk
    await tk.close()


async def test_the_hook_records_a_claim_being_checked_and_paid(toolkit, make_model):
    model = make_model(
        script=[
            AIMessage(content="", tool_calls=[{"name": n, "args": a, "id": f"c{i}"}])
            for i, (n, a) in enumerate(CALLS)
        ]
    )
    events: list[ToolCallEvent] = []
    agent = ServicingAgent(model, toolkit, system_prompt="Review the claim.")
    turn = await agent.start_conversation(on_tool_call=events.append).send(CLAIM)

    assert [t["function"]["name"] for t in model.bound_tools] == NAMES
    assert turn.stop_reason == "final"
    assert events == [
        ToolCallEvent(
            step=step,
            position=0,
            name=name,
            args=args,
            result_text=json.dumps(ANSWERS[name], indent=2),
            is_error=False,
            failure=None,
        )
        for step, (name, args) in enumerate(CALLS, start=1)
    ]
