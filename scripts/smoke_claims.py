"""End-to-end smoke test of claim documents and the claims-processing MCP server.

Run after `docker compose --env-file .env -f infra/docker-compose.yml --profile claims
up -d --build`. Reads the dev-tester, document-portal and claims-processing client
secrets from the local .env, or the file given with `--env-file` (never printed). Each
run uploads a document to one seeded claim and pays it, so it picks one that is still
in review and has no documents. Exits non-zero on failure.
"""

import asyncio
import uuid
from io import BytesIO
from pathlib import Path

import httpx
import jwt
import smoke_lib
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
from smoke_lib import Checks

URL = "http://localhost:8105/mcp"
CORE_READ_URL = "http://localhost:8101/mcp"
API_URL = "http://localhost:8000"
TOOLS = {
    "get_claim_file",
    "read_document",
    "place_hold",
    "release_hold",
    "mark_verified",
    "email_member",
}
PORTAL_SCOPES = {"documents:write", "documents:original"}
FILE_NAME = "smoke-invoice.pdf"
SEEDED_MEMBERS = 500
# Reading a PDF takes up to 10 seconds, after any uploads ahead of it. Giving up
# sooner would leave one that lands later, perhaps after a reset.
UPLOAD_TIMEOUT = 60
checks = Checks()
check = checks.check


async def call(token: str, tool: str, args: dict, *, url: str = URL) -> dict:
    result = await smoke_lib.call(url, token, tool, args)
    if result.isError:
        raise RuntimeError(f"{tool} returned an error: {result.content[0].text}")
    return result.structuredContent


def key() -> str:
    return str(uuid.uuid4())


async def portal_token(env_file: Path) -> str:
    return await smoke_lib.client_token(
        env_file, "document-portal", "DOCUMENT_PORTAL_CLIENT_SECRET"
    )


async def claims_token(env_file: Path) -> str:
    """The claims-processing server's own login, which the agent never holds."""
    return await smoke_lib.client_token(
        env_file, "claims-processing", "CLAIMS_PROCESSING_CLIENT_SECRET"
    )


def small_pdf(text: str) -> bytes:
    """One page that says ``text``: ASCII, without brackets or backslashes."""
    writer = PdfWriter()
    page = writer.add_blank_page(width=300, height=200)
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
    )
    content = DecodedStreamObject()
    content.set_data(f"BT /F1 12 Tf 20 150 Td ({text}) Tj ET".encode("ascii"))
    page[NameObject("/Contents")] = writer._add_object(content)
    out = BytesIO()
    writer.write(out)
    return out.getvalue()


async def _post_pdf(token: str, claim_id: str, pdf: bytes) -> httpx.Response:
    async with httpx.AsyncClient(timeout=UPLOAD_TIMEOUT) as http:
        return await http.post(
            f"{API_URL}/claims/{claim_id}/documents",
            params={"file_name": FILE_NAME},
            content=pdf,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/pdf",
            },
        )


async def _get_original(token: str, document_id: str) -> httpx.Response:
    async with httpx.AsyncClient(timeout=10) as http:
        return await http.get(
            f"{API_URL}/documents/{document_id}/file",
            headers={"Authorization": f"Bearer {token}"},
        )


async def upload(portal: str, claim_id: str, pdf: bytes) -> dict:
    """Add a PDF to a claim. Returns once the insurer has stored it."""
    resp = await _post_pdf(portal, claim_id, pdf)
    resp.raise_for_status()
    return resp.json()


async def find_claim(token: str) -> tuple[str, str]:
    """Member and claim ID of a claim in review that nothing has touched yet."""
    for number in range(1, SEEDED_MEMBERS + 1):
        member_id = f"M-{number:06d}"
        listed = await call(
            token,
            "list_member_claims",
            {"member_id": member_id, "status": "in_review"},
            url=CORE_READ_URL,
        )
        for claim in listed["claims"]:
            claim_id = claim["claim_id"]
            file = await call(token, "get_claim_file", {"claim_id": claim_id})
            if not (file["on_hold"] or file["verified"] or file["documents"]):
                return member_id, claim_id
    raise RuntimeError("no seeded claim fits")


def check_portal_token(portal: str) -> None:
    # Only looked at, not trusted: the servers check the signature.
    claims = jwt.decode(portal, options={"verify_signature": False})
    audience = claims.get("aud")
    check(
        "the portal's token is for the insurer's API only",
        audience in ("mock-enterprise", ["mock-enterprise"]),
        str(audience),
    )
    scopes = claims.get("scope", "")
    check(
        "the portal's token has its two scopes only",
        set(scopes.split()) == PORTAL_SCOPES,
        scopes,
    )


async def check_claims_login(
    claims: str, claim_id: str, document_id: str, pdf: bytes
) -> None:
    """Its token is good for the API, but not for adding or fetching a file."""
    refused = await _post_pdf(claims, claim_id, pdf)
    check(
        "the upload route forbids claims-processing",
        refused.status_code == 403,
        f"HTTP {refused.status_code}",
    )
    refused = await _get_original(claims, document_id)
    check(
        "the original file route forbids claims-processing",
        refused.status_code == 403,
        f"HTTP {refused.status_code}",
    )


async def check_documents(token: str, portal: str, claims: str, claim_id: str) -> None:
    text = f"SMOKE-MARK {uuid.uuid4().hex}"
    pdf = small_pdf(text)
    document = await upload(portal, claim_id, pdf)
    document_id = document["document_id"]
    check("the portal uploads a PDF", True, f"{document_id} on {claim_id}")

    original = await _get_original(portal, document_id)
    check(
        "the download is the file that was uploaded",
        original.status_code == 200 and original.content == pdf,
        f"HTTP {original.status_code}, {len(original.content)} bytes",
    )

    refused = await _post_pdf(token, claim_id, pdf)
    check(
        "the upload route refuses dev-tester",
        refused.status_code == 401,
        f"HTTP {refused.status_code}",
    )
    refused = await _get_original(token, document_id)
    check(
        "the original file route refuses dev-tester",
        refused.status_code == 401,
        f"HTTP {refused.status_code}",
    )

    await check_claims_login(claims, claim_id, document_id, pdf)

    file = await call(token, "get_claim_file", {"claim_id": claim_id})
    check(
        "get_claim_file lists the upload alone, and its hold",
        [d["document_id"] for d in file["documents"]] == [document_id]
        and file["hold_reason"] == "document_review"
        and not file["verified"],
        str(file["hold_reason"]),
    )
    read = await call(token, "read_document", {"document_id": document_id})
    check(
        "read_document returns its text",
        text in read["text"] and read["claim_id"] == claim_id,
    )


async def check_payment(token: str, claim_id: str) -> None:
    released = await call(
        token, "release_hold", {"claim_id": claim_id, "idempotency_key": key()}
    )
    check(
        "release_hold sends nothing for an unverified claim",
        released["payment"] is None and released["claim_status"] == "in_review",
        released["claim_status"],
    )
    hold = await call(
        token,
        "place_hold",
        {
            "claim_id": claim_id,
            "reason": "missing_information",
            "idempotency_key": key(),
        },
    )
    check("place_hold places a hold", hold["reason"] == "missing_information")
    verified = await call(
        token, "mark_verified", {"claim_id": claim_id, "idempotency_key": key()}
    )
    check(
        "mark_verified sends nothing for a claim on hold",
        verified["payment"] is None and verified["claim_status"] == "approved",
        verified["claim_status"],
    )
    released = await call(
        token, "release_hold", {"claim_id": claim_id, "idempotency_key": key()}
    )
    payment = released["payment"]
    check(
        "release_hold sends a verified claim's payment",
        payment is not None and released["claim_status"] == "paid",
        payment["payment_id"] if payment else "no payment",
    )
    status = await call(
        token, "get_claim_status", {"claim_id": claim_id}, url=CORE_READ_URL
    )
    check(
        "get_claim_status shows the payment",
        status["status"] == "paid"
        and status["payments"] == [payment]
        and payment["amount_pence"] == status["amount_pence"],
        f"{status['amount_pence']} pence",
    )


async def check_email(token: str, member_id: str) -> None:
    subject = f"Smoke test {uuid.uuid4().hex[:8]}"
    sent = await call(
        token,
        "email_member",
        {
            "member_id": member_id,
            "subject": subject,
            "body": "Your claim has been paid.",
            "idempotency_key": key(),
        },
    )
    history = await call(
        token,
        "get_correspondence_history",
        {"member_id": member_id, "limit": 1},
        url=CORE_READ_URL,
    )
    check(
        "email_member sends, and the member's history shows it",
        sent["channel"] == "email"
        and [m["subject"] for m in history["correspondence"]] == [subject],
    )


async def check_refused(name: str, headers: dict) -> None:
    try:
        async with httpx.AsyncClient(timeout=10) as http:
            r = await http.post(URL, json={}, headers=headers)
        check(name, r.status_code == 401, f"HTTP {r.status_code}")
    except httpx.HTTPError as exc:
        check(name, False, repr(exc))


async def main(env_file: Path) -> None:
    # Needs no token, so it runs even when the login server is down.
    await check_refused("claims-processing refuses unauthenticated (401)", {})

    try:
        token = await smoke_lib.dev_token(env_file)
        portal = await portal_token(env_file)
        claims = await claims_token(env_file)
    except httpx.HTTPStatusError as exc:
        status = f"HTTP {exc.response.status_code}"
        check("the three logins' tokens obtained", False, status)
        return
    except httpx.HTTPError as exc:
        check("the three logins' tokens obtained", False, repr(exc))
        return
    check("the three logins' tokens obtained", True, "HTTP 200")
    check_portal_token(portal)
    await check_refused(
        "claims-processing refuses the portal's token (401)",
        {"Authorization": f"Bearer {portal}"},
    )

    try:
        names = {t.name for t in await smoke_lib.list_tools(URL, token)}
        check("claims-processing lists 6 tools", names == TOOLS, f"got {len(names)}")
        member_id, claim_id = await find_claim(token)
        await check_documents(token, portal, claims, claim_id)
        await check_payment(token, claim_id)
        await check_email(token, member_id)
    except Exception as exc:  # noqa: BLE001
        check("tool calls", False, repr(exc))


if __name__ == "__main__":
    asyncio.run(main(smoke_lib.env_file_arg(None)))
    checks.finish()
