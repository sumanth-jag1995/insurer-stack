"""The sample claim documents, and the payment hold each one places.

The PDFs in samples/ are committed files made by
scripts/make_sample_documents.py, so seeding needs no PDF writer. They are our
own, so they are read in this process with extract_pdf, once per process.
"""

import json
from functools import cache
from pathlib import Path

from mock_enterprise.documents import PdfText, extract_pdf
from mock_enterprise.enums import HoldReason
from mock_enterprise.models import Base, Claim, Document, Member, PaymentHold

_SAMPLES = Path(__file__).parent / "samples"
_UPLOADER = "document-portal"


@cache
def _samples() -> tuple[tuple[dict, bytes, PdfText], ...]:
    manifest = json.loads((_SAMPLES / "manifest.json").read_text(encoding="utf-8"))
    files = [(entry, (_SAMPLES / entry["sample"]).read_bytes()) for entry in manifest]
    return tuple((entry, data, extract_pdf(data)) for entry, data in files)


def document_rows(claims: list[Claim], members: list[Member]) -> list[Base]:
    """The samples that belong to these claims, each claim held for review.

    A sample is used only if its claim exists with the member and amount it was
    made for, and it names that member: another rng_seed gives other people the
    same IDs.
    """
    claims_by_id = {c.claim_id: c for c in claims}
    members_by_id = {m.member_id: m for m in members}
    rows: list[Base] = []
    held: set[str] = set()
    for entry, content, found in _samples():
        claim = claims_by_id.get(entry["claim_id"])
        if claim is None or (claim.member_id, claim.amount_pence) != (
            entry["member_id"],
            entry["amount_pence"],
        ):
            continue
        member = members_by_id[claim.member_id]
        if f"{member.first_name} {member.last_name}" not in found.text:
            continue
        rows.append(
            Document(
                document_id=entry["document_id"],
                claim_id=claim.claim_id,
                file_name=entry["file_name"],
                content=content,
                text=found.text,
                pages=found.pages,
                uploaded_at=claim.submitted_at,
            )
        )
        if claim.claim_id not in held:
            held.add(claim.claim_id)
            rows.append(
                PaymentHold(
                    claim_id=claim.claim_id,
                    reason=HoldReason.DOCUMENT_REVIEW,
                    placed_by=_UPLOADER,
                    placed_at=claim.submitted_at,
                )
            )
    return rows
