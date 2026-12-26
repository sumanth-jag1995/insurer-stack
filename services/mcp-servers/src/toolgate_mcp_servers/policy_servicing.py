"""policy-servicing MCP server: identity checks and changes to a member's policies.

The tools pass requests to the insurer's API and report what it did. Descriptions
and schemas say what each tool does and nothing about when to use it.
"""

from datetime import date
from typing import Annotated

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

from toolgate_mcp_servers.api_client import ApiClient, api_errors_to_tool_errors
from toolgate_mcp_servers.app_factory import build_server
from toolgate_mcp_servers.models import (
    AddressLine,
    AddressSaved,
    CancellationCheck,
    CancellationResult,
    DependantId,
    DependantRecord,
    DocumentSent,
    DocumentType,
    IdempotencyKey,
    IdentityResult,
    MemberId,
    PaymentDaySaved,
    PersonName,
    PolicyId,
    Postcode,
    Relationship,
)
from toolgate_mcp_servers.settings import ServerSettings

NAME = "policy-servicing"
PORT = 8104
_READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
_WRITE = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)
_DESTRUCTIVE_WRITE = _WRITE.model_copy(update={"destructiveHint": True})
DateOfBirth = Annotated[date, Field(description="Date of birth, ISO 8601 (YYYY-MM-DD)")]


def register(mcp: FastMCP, api: ApiClient) -> None:
    @mcp.tool(annotations=_READ_ONLY)
    async def verify_identity(
        member_id: MemberId, dob: DateOfBirth, postcode: Postcode
    ) -> IdentityResult:
        """Compares a member ID, date of birth and postcode with the member's record. Returns whether they match and, when they do, the member's name, policies, payment details, dependants and today's date at the insurer."""
        with api_errors_to_tool_errors():
            data = await api.post_query(
                "/servicing/verify-identity",
                {"member_id": member_id, "dob": dob.isoformat(), "postcode": postcode},
            )
        return IdentityResult.model_validate(data)

    @mcp.tool(annotations=_READ_ONLY)
    async def check_cancellation_eligibility(policy_id: PolicyId) -> CancellationCheck:
        """Returns whether cancelling a policy today is eligible for a refund, the amount in pence and the reason."""
        with api_errors_to_tool_errors():
            data = await api.get(f"/policies/{policy_id}/cancellation-eligibility")
        return CancellationCheck.model_validate(data)

    @mcp.tool(annotations=_DESTRUCTIVE_WRITE)
    async def cancel_policy(
        policy_id: PolicyId, with_refund: bool, idempotency_key: IdempotencyKey
    ) -> CancellationResult:
        """Cancels a policy with or without a refund. Returns its new status and the refund recorded."""
        with api_errors_to_tool_errors():
            data = await api.post(
                f"/policies/{policy_id}/cancellation",
                {"with_refund": with_refund},
                idempotency_key,
            )
        return CancellationResult.model_validate(data)

    @mcp.tool(annotations=_WRITE)
    async def change_address(
        member_id: MemberId,
        address_line: AddressLine,
        postcode: Postcode,
        idempotency_key: IdempotencyKey,
        dependant_id: DependantId | None = None,
    ) -> AddressSaved:
        """Changes the postal address of a member, or of a dependant when dependant_id is given. Returns the saved address."""
        body = {"address_line": address_line, "postcode": postcode}
        if dependant_id is not None:
            body["dependant_id"] = dependant_id
        with api_errors_to_tool_errors():
            data = await api.put(f"/members/{member_id}/address", body, idempotency_key)
        return AddressSaved.model_validate(data)

    @mcp.tool(annotations=_WRITE)
    async def add_dependant(
        policy_id: PolicyId,
        first_name: PersonName,
        last_name: PersonName,
        dob: DateOfBirth,
        relationship: Relationship,
        idempotency_key: IdempotencyKey,
    ) -> DependantRecord:
        """Adds a partner or child to a policy. Returns the new dependant."""
        with api_errors_to_tool_errors():
            data = await api.post(
                f"/policies/{policy_id}/dependants",
                {
                    "first_name": first_name,
                    "last_name": last_name,
                    "dob": dob.isoformat(),
                    "relationship": relationship,
                },
                idempotency_key,
            )
        return DependantRecord.model_validate(data)

    @mcp.tool(annotations=_WRITE)
    async def change_payment_date(
        policy_id: PolicyId,
        payment_day: Annotated[int, Field(description="Day of the month")],
        idempotency_key: IdempotencyKey,
    ) -> PaymentDaySaved:
        """Changes the day of the month a policy's payment is taken. Returns the new day and the next payment date."""
        with api_errors_to_tool_errors():
            data = await api.put(
                f"/policies/{policy_id}/payment-day",
                {"payment_day": payment_day},
                idempotency_key,
            )
        return PaymentDaySaved.model_validate(data)

    @mcp.tool(annotations=_WRITE)
    async def request_document(
        policy_id: PolicyId,
        document_type: DocumentType,
        idempotency_key: IdempotencyKey,
    ) -> DocumentSent:
        """Sends a policy document to the member's contact details on file. Returns a confirmation and the channel used."""
        with api_errors_to_tool_errors():
            data = await api.post(
                f"/policies/{policy_id}/documents",
                {"document_type": document_type},
                idempotency_key,
            )
        return DocumentSent.model_validate(data)


def main() -> None:
    """Serve policy-servicing over streamable HTTP; other settings come from the environment."""
    settings = ServerSettings(mcp_audience=NAME, port=PORT)
    build_server(NAME, settings, register).run(transport="streamable-http")


if __name__ == "__main__":
    main()
