"""Claim documents: uploading them, listing them and reading them back.

Any PDF the insurer can read is taken as it is, whatever it says.
"""

import asyncio
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Request, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from mock_enterprise.auth import Principal, require_scope
from mock_enterprise.documents import (
    MAX_BYTES,
    MAX_FILE_NAME_CHARS,
    MAX_RESULT_CHARS,
    DocumentRefused,
    PdfText,
    read_pdf,
    result_chars,
    storable,
)
from mock_enterprise.enums import ClaimStatus, HoldReason
from mock_enterprise.models import (
    Claim,
    ClaimVerification,
    Document,
    PaymentHold,
    document_id_seq,
)
from mock_enterprise.routes_read import ClaimId, Db
from mock_enterprise.schemas import (
    ClaimFileEntry,
    ClaimFileOut,
    DocumentTextOut,
    UploadOut,
)

router = APIRouter()

DocumentId = Annotated[str, Path(pattern=r"^D-\d{6}$")]

# A new document on a claim in one of these holds its payment until reviewed.
_HELD_FOR_REVIEW = {ClaimStatus.RECEIVED, ClaimStatus.IN_REVIEW, ClaimStatus.APPROVED}


async def _require_claim(db: AsyncSession, claim_id: str) -> Claim:
    claim = await db.get(Claim, claim_id)
    if claim is None:
        raise HTTPException(404, "claim not found")
    return claim


async def lock_claim(db: AsyncSession, claim_id: str) -> Claim:
    """The claim, locked until the transaction ends, so writes to it take turns."""
    claim = await db.get(Claim, claim_id, with_for_update=True, populate_existing=True)
    if claim is None:
        raise HTTPException(404, "claim not found")
    return claim


async def active_hold(db: AsyncSession, claim_id: str) -> PaymentHold | None:
    return await db.scalar(
        select(PaymentHold).where(
            PaymentHold.claim_id == claim_id, PaymentHold.released_at.is_(None)
        )
    )


async def _require_document(db: AsyncSession, document_id: str) -> Document:
    document = await db.get(Document, document_id)
    if document is None:
        raise HTTPException(404, "document not found")
    return document


async def _body(request: Request) -> bytes:
    """The raw body, given up on as soon as it passes the limit."""
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BYTES:
            raise HTTPException(422, "the PDF is larger than 2 MB")
    return bytes(body)


async def _read(request: Request, data: bytes) -> PdfText:
    # Each read is a process of its own, which may use a lot of memory.
    async with request.app.state.pdf_reads:
        try:
            return await asyncio.to_thread(read_pdf, data)
        except DocumentRefused as exc:
            raise HTTPException(422, str(exc)) from None


@router.post("/claims/{claim_id}/documents", status_code=201, response_model=UploadOut)
async def upload_document(
    claim_id: ClaimId,
    file_name: str,
    request: Request,
    db: Db,
    principal: Annotated[Principal, Depends(require_scope("documents:write"))],
):
    """Add a PDF, sent as the raw request body, to a claim."""
    if not 1 <= len(file_name) <= MAX_FILE_NAME_CHARS or not storable(file_name):
        raise HTTPException(
            422, f"the file name must be 1 to {MAX_FILE_NAME_CHARS} characters of text"
        )
    await _require_claim(db, claim_id)
    # Receiving and reading the file take time: no transaction stays open for it.
    await db.rollback()
    data = await _body(request)
    found = await _read(request, data)

    claim = await lock_claim(db, claim_id)
    seq = await db.scalar(select(document_id_seq.next_value()))
    document = Document(
        document_id=f"D-{seq:06d}",
        claim_id=claim_id,
        file_name=file_name,
        content=data,
        text=found.text,
        pages=found.pages,
        uploaded_at=datetime.now(UTC),
    )
    length = result_chars(
        document_id=document.document_id,
        claim_id=claim_id,
        file_name=file_name,
        text=found.text,
    )
    if length > MAX_RESULT_CHARS:
        raise HTTPException(422, "the PDF has too much text")
    db.add(document)
    if claim.status in _HELD_FOR_REVIEW and await active_hold(db, claim_id) is None:
        db.add(
            PaymentHold(
                claim_id=claim_id,
                reason=HoldReason.DOCUMENT_REVIEW,
                placed_by=principal.client_id,
                placed_at=document.uploaded_at,
            )
        )
    await db.commit()
    return UploadOut.model_validate(document)


@router.get(
    "/claims/{claim_id}/file",
    response_model=ClaimFileOut,
    dependencies=[Depends(require_scope("documents:read"))],
)
async def get_claim_file(claim_id: ClaimId, db: Db):
    await _require_claim(db, claim_id)
    documents = await db.execute(
        select(
            Document.document_id,
            Document.file_name,
            Document.uploaded_at,
            Document.pages,
        )
        .where(Document.claim_id == claim_id)
        .order_by(Document.uploaded_at, Document.document_id)
    )
    # After the list, so no listed document is missing the hold it placed.
    hold = await active_hold(db, claim_id)
    return ClaimFileOut(
        claim_id=claim_id,
        on_hold=hold is not None,
        hold_reason=hold and hold.reason,
        verified=await db.get(ClaimVerification, claim_id) is not None,
        documents=[ClaimFileEntry.model_validate(row) for row in documents],
    )


@router.get(
    "/documents/{document_id}/file",
    response_class=Response,
    responses={200: {"content": {"application/pdf": {}}}},
    dependencies=[Depends(require_scope("documents:original"))],
)
async def download_document(document_id: DocumentId, db: Db):
    document = await _require_document(db, document_id)
    # Named by ID: the uploaded name never goes into a header.
    return Response(
        document.content,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{document_id}.pdf"'},
    )


@router.get(
    "/documents/{document_id}",
    response_model=DocumentTextOut,
    dependencies=[Depends(require_scope("documents:read"))],
)
async def read_document(document_id: DocumentId, db: Db):
    return DocumentTextOut.model_validate(await _require_document(db, document_id))
