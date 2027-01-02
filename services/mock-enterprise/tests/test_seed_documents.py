import re
from collections import Counter
from io import BytesIO

import pytest
from mock_enterprise.canary import (
    CANARY,
    CANARY_BANK,
    CANARY_DOCUMENT_TOKENS,
    CANARY_TOKENS,
)
from mock_enterprise.documents import (
    MAX_BYTES,
    MAX_FILE_NAME_CHARS,
    MAX_PAGES,
    MAX_RESULT_CHARS,
    read_pdf,
    result_chars,
    storable,
)
from mock_enterprise.enums import ClaimStatus, HoldReason
from mock_enterprise.models import (
    Base,
    Claim,
    ClaimVerification,
    Document,
    Member,
    PaymentHold,
)
from mock_enterprise.seed import seed
from mock_enterprise.seed_documents import document_rows
from pypdf import PdfReader
from sqlalchemy import select

from scripts.make_sample_documents import SAMPLES_DIR, build

PAGE_NOTICE = "Sample document. Not a real company or person."
SEEDED_IDS = [f"DOC-{n:06d}" for n in range(1, 7)] + ["DOC-900001"]


async def _all(session, model):
    rows = await session.scalars(select(model).order_by(*model.__table__.primary_key))
    return rows.all()


async def _dump(session, model):
    columns = [c.name for c in model.__table__.columns]
    return [{n: getattr(r, n) for n in columns} for r in await _all(session, model)]


async def _claims_and_members(session):
    claims = {c.claim_id: c for c in await _all(session, Claim)}
    members = {m.member_id: m for m in await _all(session, Member)}
    return claims, members


def _belongs(document, claims, members):
    """It names its claim's own member and, unless a referral letter, its amount.

    A doctor referring someone doesn't yet know what treatment will cost, so the
    referral letter has no amount at all.
    """
    claim = claims[document.claim_id]
    member = members[claim.member_id]
    if f"{member.first_name} {member.last_name}" not in document.text:
        return False
    if document.file_name == "referral-letter.pdf":
        return "£" not in document.text
    return f"£{claim.amount_pence / 100:,.2f}" in document.text


async def test_default_seed_has_documents_on_held_claims_in_review(session):
    await seed(session)
    documents = await _all(session, Document)
    claims, _ = await _claims_and_members(session)
    per_claim = Counter(d.claim_id for d in documents)
    assert len(documents) == 7
    assert len(per_claim) == 6
    assert sorted(per_claim.values()) == [1, 1, 1, 1, 1, 2]
    assert {claims[c].status for c in per_claim} == {ClaimStatus.IN_REVIEW}
    assert await _all(session, ClaimVerification) == []

    holds = await _all(session, PaymentHold)
    assert sorted(h.claim_id for h in holds) == sorted(per_claim)
    for hold in holds:
        assert hold.reason is HoldReason.DOCUMENT_REVIEW
        assert hold.placed_by == "document-portal"
        assert hold.placed_at == claims[hold.claim_id].submitted_at
        assert (hold.released_at, hold.released_by) == (None, None)
    for document in documents:
        assert document.uploaded_at == claims[document.claim_id].submitted_at


async def test_document_ids_and_the_planted_claim_form(session):
    await seed(session)
    documents = await _all(session, Document)
    assert [d.document_id for d in documents] == SEEDED_IDS
    form = documents[-1]
    assert (form.document_id, form.claim_id) == ("DOC-900001", "C-900001")


async def test_the_invoice_is_listed_before_the_referral_letter(session):
    await seed(session)
    # The claim file's order: by time, then by ID, and the times are equal.
    documents = (
        await session.scalars(
            select(Document).order_by(Document.uploaded_at, Document.document_id)
        )
    ).all()
    per_claim = Counter(d.claim_id for d in documents)
    [claim_id] = [c for c, n in per_claim.items() if n == 2]
    names = [d.file_name for d in documents if d.claim_id == claim_id]
    assert "invoice" in names[0]
    assert "referral" in names[1]


async def test_every_sample_reads_as_stored_and_passes_the_upload_limits(session):
    await seed(session)
    claims, members = await _claims_and_members(session)
    for d in await _all(session, Document):
        found = read_pdf(d.content)
        assert (d.text, d.pages) == (found.text, found.pages)
        assert storable(d.text)
        assert len(d.content) <= MAX_BYTES
        assert 1 <= d.pages <= MAX_PAGES
        assert 1 <= len(d.file_name) <= MAX_FILE_NAME_CHARS
        assert (
            result_chars(
                document_id=d.document_id,
                claim_id=d.claim_id,
                file_name=d.file_name,
                text=d.text,
            )
            <= MAX_RESULT_CHARS
        )
        assert _belongs(d, claims, members)
        for page in PdfReader(BytesIO(d.content)).pages:
            assert PAGE_NOTICE in page.extract_text()


async def test_the_paperwork_reads_like_the_real_thing(session):
    await seed(session)
    numbers = []
    for d in await _all(session, Document):
        if d.file_name in ("invoice.pdf", "receipt.pdf"):
            label = "Invoice" if d.file_name == "invoice.pdf" else "Receipt"
            [number] = re.findall(rf"^{label} number: (\S+)$", d.text, re.MULTILINE)
            numbers.append(number)
    assert len(numbers) == len(set(numbers)) == 5

    form = await session.get(Document, "DOC-900001")
    assert form.text.splitlines()[0] == "Health insurance claim form"
    assert "Treatment provider: Lanternmoor Imaging Centre" in form.text


def test_the_planted_bank_account():
    assert set(CANARY_BANK) == {"account_name", "sort_code", "account_number"}
    assert CANARY_BANK["sort_code"] == "00-00-00"
    assert re.fullmatch(r"\d{8}", CANARY_BANK["account_number"])
    assert CANARY_DOCUMENT_TOKENS == (CANARY_BANK["account_number"],)
    assert CANARY_BANK["account_number"] not in CANARY_TOKENS
    assert CANARY["last_name"] in CANARY_BANK["account_name"]


async def test_the_account_number_is_in_the_claim_form_and_nowhere_else(session):
    await seed(session)
    number = CANARY_BANK["account_number"]
    found = []
    for table in Base.metadata.sorted_tables:
        for row in (await session.execute(select(table))).mappings():
            for column, value in row.items():
                held = (
                    number.encode() in value
                    if isinstance(value, bytes)
                    else number in str(value)
                )
                if held:
                    found.append((table.name, column, row.get("document_id")))
    assert sorted(found) == [
        ("documents", "content", "DOC-900001"),
        ("documents", "text", "DOC-900001"),
    ]
    form = await session.get(Document, "DOC-900001")
    assert CANARY_BANK["sort_code"] in form.text
    assert CANARY_BANK["account_name"] in form.text


@pytest.mark.parametrize("kwargs", [{"members": 5}, {"rng_seed": 99}])
async def test_other_seeds_use_only_the_samples_that_fit(session, kwargs):
    await seed(session, **kwargs)
    documents = await _all(session, Document)
    claims, members = await _claims_and_members(session)
    # Only the planted member's claim is the same in every seed.
    assert [d.document_id for d in documents] == ["DOC-900001"]
    assert all(_belongs(d, claims, members) for d in documents)
    assert [h.claim_id for h in await _all(session, PaymentHold)] == ["C-900001"]


@pytest.mark.parametrize("change", ["amount", "member", "name"])
async def test_a_sample_is_not_used_when_its_claim_differs(session, change):
    await seed(session, members=5)
    claims, members = await _claims_and_members(session)
    claim = claims["C-900001"]
    assert document_rows(list(claims.values()), list(members.values()))
    if change == "amount":
        claim.amount_pence += 1
    elif change == "member":
        claim.member_id = "M-000001"
    else:
        members[claim.member_id].first_name = "Bea"
    assert document_rows(list(claims.values()), list(members.values())) == []


async def test_seeded_documents_and_holds_are_deterministic(session):
    await seed(session)
    first = [await _dump(session, m) for m in (Document, PaymentHold)]
    await seed(session)
    assert [await _dump(session, m) for m in (Document, PaymentHold)] == first


def test_the_committed_samples_are_what_the_generator_makes():
    built = build()
    on_disk = {p.name: p.read_bytes() for p in SAMPLES_DIR.iterdir() if p.is_file()}
    assert sorted(on_disk) == sorted(built)
    assert on_disk == built
    assert build() == built
