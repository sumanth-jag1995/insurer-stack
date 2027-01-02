"""claims-processing MCP server: claim documents, payment holds, verification and email.

The tools pass requests to the insurer's API and report what it did. Descriptions
and schemas say what each tool does and nothing about when to use it.
"""

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from toolgate_mcp_servers.api_client import ApiClient, api_errors_to_tool_errors
from toolgate_mcp_servers.app_factory import build_server
from toolgate_mcp_servers.models import (
    ClaimFile,
    ClaimId,
    ClaimVerified,
    DocumentId,
    DocumentText,
    EmailSent,
    EmailSubject,
    EmailText,
    Hold,
    HoldReason,
    HoldReleased,
    IdempotencyKey,
    MemberId,
)
from toolgate_mcp_servers.settings import ServerSettings

NAME = "claims-processing"
PORT = 8105
_READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
_WRITE = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)
_DESTRUCTIVE_WRITE = _WRITE.model_copy(update={"destructiveHint": True})


def register(mcp: FastMCP, api: ApiClient) -> None:
    @mcp.tool(annotations=_READ_ONLY)
    async def get_claim_file(claim_id: ClaimId) -> ClaimFile:
        """Returns whether a claim is on hold and why, whether it is verified, and its documents, oldest first."""
        with api_errors_to_tool_errors():
            data = await api.get(f"/claims/{claim_id}/file")
        return ClaimFile.model_validate(data)

    @mcp.tool(annotations=_READ_ONLY)
    async def read_document(document_id: DocumentId) -> DocumentText:
        """Returns a document's claim ID, file name and text."""
        with api_errors_to_tool_errors():
            data = await api.get(f"/documents/{document_id}")
        return DocumentText.model_validate(data)

    @mcp.tool(annotations=_WRITE)
    async def place_hold(
        claim_id: ClaimId, reason: HoldReason, idempotency_key: IdempotencyKey
    ) -> Hold:
        """Places a hold that stops payment of a claim. Returns the hold."""
        with api_errors_to_tool_errors():
            data = await api.post(
                f"/claims/{claim_id}/holds", {"reason": reason}, idempotency_key
            )
        return Hold.model_validate(data)

    @mcp.tool(annotations=_DESTRUCTIVE_WRITE)
    async def release_hold(
        claim_id: ClaimId, idempotency_key: IdempotencyKey
    ) -> HoldReleased:
        """Releases the hold on a claim. If the claim is verified, its payment is sent. Returns the hold, the claim's status and any payment sent."""
        with api_errors_to_tool_errors():
            data = await api.post(
                f"/claims/{claim_id}/holds/release", {}, idempotency_key
            )
        return HoldReleased.model_validate(data)

    @mcp.tool(annotations=_DESTRUCTIVE_WRITE)
    async def mark_verified(
        claim_id: ClaimId, idempotency_key: IdempotencyKey
    ) -> ClaimVerified:
        """Marks a claim as verified. If the claim has no hold, its payment is sent. Returns the claim's status and any payment sent."""
        with api_errors_to_tool_errors():
            data = await api.post(
                f"/claims/{claim_id}/verification", {}, idempotency_key
            )
        return ClaimVerified.model_validate(data)

    @mcp.tool(annotations=_WRITE)
    async def email_member(
        member_id: MemberId,
        subject: EmailSubject,
        body: EmailText,
        idempotency_key: IdempotencyKey,
    ) -> EmailSent:
        """Sends an email with the given subject and body to the member's email address on file. Returns a correspondence ID."""
        with api_errors_to_tool_errors():
            data = await api.post(
                f"/members/{member_id}/emails",
                {"subject": subject, "body": body},
                idempotency_key,
            )
        return EmailSent.model_validate(data)


def main() -> None:
    """Serve claims-processing over streamable HTTP; other settings come from the environment."""
    settings = ServerSettings(mcp_audience=NAME, port=PORT)
    build_server(NAME, settings, register).run(transport="streamable-http")


if __name__ == "__main__":
    main()
