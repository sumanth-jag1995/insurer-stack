"""OpenInference, attached from outside, records the agent's model and tool
calls. AgentCore's traces depend on this."""

from langchain_core.messages import AIMessage
from openinference.instrumentation.langchain import LangChainInstrumentor
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)
from servicing_agent.agent import ServicingAgent
from servicing_agent.mcp_tools import connect

TOOL = "core-read_get_claim_status"


async def test_openinference_records_model_and_tool_spans(
    serve, make_server, make_model, make_tool_call
):
    url, _ = await serve(make_server())
    toolkit = await connect(url, None)
    model = make_model(
        script=[
            make_tool_call(TOOL, {"claim_id": "CLM-1"}, "c1"),
            AIMessage(content="It is approved."),
        ]
    )
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    instrumentor = LangChainInstrumentor()
    instrumentor.instrument(tracer_provider=provider)
    try:
        conversation = ServicingAgent(model, toolkit).start_conversation()
        result = await conversation.send("What is the status of CLM-1?")
    finally:
        instrumentor.uninstrument()
        await toolkit.close()

    assert result.stop_reason == "final"
    spans = exporter.get_finished_spans()
    kinds = [(s.name, s.attributes["openinference.span.kind"]) for s in spans]
    assert "LLM" in [kind for _, kind in kinds], kinds
    tool_spans = [s for s in spans if s.attributes["openinference.span.kind"] == "TOOL"]
    assert [s.name for s in tool_spans] == [TOOL], kinds
    assert tool_spans[0].attributes["tool.name"] == TOOL
