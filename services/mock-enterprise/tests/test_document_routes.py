"""Uploading, listing and reading claim documents."""

import asyncio
import threading
import time
from datetime import UTC, date, datetime
from io import BytesIO

import pytest
import pytest_asyncio
from mock_enterprise import routes_claims
from mock_enterprise.documents import MAX_BYTES, read_pdf, result_chars
from mock_enterprise.enums import ClaimStatus, HoldReason, ProcedureCode
from mock_enterprise.models import Claim, Document, PaymentHold
from pdf_files import hidden_text_pdf, mapped_pdf, simple_pdf
from pypdf import PdfWriter
from sqlalchemy import delete, func, select, text, update

CLAIM = "C-700001"
SCOPES = ("documents:read", "documents:write", "documents:original")
HELD = [ClaimStatus.RECEIVED, ClaimStatus.IN_REVIEW, ClaimStatus.APPROVED]
NOT_HELD = [ClaimStatus.REJECTED, ClaimStatus.PAID]


@pytest.fixture
def headers(make_token):
    return make_token(SCOPES, azp="document-portal")


@pytest_asyncio.fixture
async def add_claim(client, session):
    """Put a claim of our own beside the seeded ones."""

    async def _add(claim_id=CLAIM, status=ClaimStatus.RECEIVED):
        session.add(
            Claim(
                claim_id=claim_id,
                policy_id="P-900001",
                member_id="M-900001",
                procedure_code=ProcedureCode.MRI_SCAN,
                status=status,
                amount_pence=1000,
                incident_date=date(2026, 1, 2),
                submitted_at=datetime.now(UTC),
            )
        )
        await session.commit()
        return claim_id

    return _add


@pytest_asyncio.fixture
async def claim(add_claim):
    return await add_claim()


def _upload(client, headers, data, claim_id=CLAIM, file_name="invoice.pdf"):
    return client.post(
        f"/claims/{claim_id}/documents",
        params={"file_name": file_name},
        content=data,
        headers=headers,
    )


async def _uploaded(client, headers, data=None, **kwargs) -> dict:
    response = await _upload(client, headers, data or simple_pdf(), **kwargs)
    assert response.status_code == 201, response.text
    return response.json()


async def _claim_file(client, headers, claim_id=CLAIM) -> dict:
    response = await client.get(f"/claims/{claim_id}/file", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


async def _counts(session) -> tuple[int, int]:
    counts = tuple(
        [
            await session.scalar(select(func.count()).select_from(model))
            for model in (Document, PaymentHold)
        ]
    )
    await session.commit()
    return counts


async def _holds(session, claim_id=CLAIM) -> list[PaymentHold]:
    rows = await session.scalars(
        select(PaymentHold)
        .where(PaymentHold.claim_id == claim_id)
        .order_by(PaymentHold.hold_id)
        .execution_options(populate_existing=True)
    )
    found = list(rows)
    await session.commit()
    return found


async def test_upload_answers_with_the_new_document(client, headers, claim):
    out = await _uploaded(client, headers, simple_pdf(pages=2))
    uploaded_at = datetime.fromisoformat(out.pop("uploaded_at"))
    assert uploaded_at.tzinfo is not None
    assert out == {
        "document_id": "D-800000",
        "claim_id": CLAIM,
        "file_name": "invoice.pdf",
        "pages": 2,
    }


async def test_download_returns_the_identical_bytes(client, headers, claim):
    data = hidden_text_pdf()
    document_id = (await _uploaded(client, headers, data))["document_id"]
    response = await client.get(f"/documents/{document_id}/file", headers=headers)
    assert response.status_code == 200
    assert response.content == data
    assert response.headers["content-type"] == "application/pdf"
    assert response.headers["content-disposition"] == (
        f'attachment; filename="{document_id}.pdf"'
    )


async def test_read_returns_all_the_text(client, headers, claim):
    data = hidden_text_pdf()
    document_id = (await _uploaded(client, headers, data))["document_id"]
    response = await client.get(f"/documents/{document_id}", headers=headers)
    assert response.status_code == 200
    assert response.json() == {
        "document_id": document_id,
        "claim_id": CLAIM,
        "file_name": "invoice.pdf",
        "text": read_pdf(data).text,
    }


async def test_claim_file_lists_documents_oldest_first(client, headers, claim):
    assert await _claim_file(client, headers) == {
        "claim_id": CLAIM,
        "on_hold": False,
        "hold_reason": None,
        "verified": False,
        "documents": [],
    }
    sent = [
        await _uploaded(client, headers, file_name=f"{name}.pdf", data=data)
        for name, data in (("b", simple_pdf(pages=2)), ("a", simple_pdf()))
    ]
    out = await _claim_file(client, headers)
    assert (out["on_hold"], out["hold_reason"]) == (True, "document_review")
    assert out["documents"] == [
        {k: d[k] for k in ("document_id", "file_name", "uploaded_at", "pages")}
        for d in sent
    ]


async def test_claim_file_says_when_the_claim_is_verified(
    client, headers, claim, session
):
    await session.execute(
        text(
            "INSERT INTO claim_verifications (claim_id, verified_by, verified_at) "
            "VALUES (:claim_id, 'test', now())"
        ),
        {"claim_id": CLAIM},
    )
    await session.commit()
    assert (await _claim_file(client, headers))["verified"] is True


@pytest.mark.parametrize("path", ["/claims/C-123456/file", "/documents/D-123456"])
async def test_unknown_things_are_not_found(client, headers, path):
    assert (await client.get(path, headers=headers)).status_code == 404


async def test_unknown_original_is_not_found(client, headers):
    response = await client.get("/documents/D-123456/file", headers=headers)
    assert response.status_code == 404
    assert response.json() == {"detail": "document not found"}


@pytest.mark.parametrize("status", HELD)
async def test_upload_to_an_open_claim_holds_payment(
    client, headers, add_claim, session, status
):
    await add_claim(status=status)
    await _uploaded(client, headers)
    [hold] = await _holds(session)
    assert hold.reason == HoldReason.DOCUMENT_REVIEW
    assert hold.placed_by == "document-portal"
    assert hold.placed_at is not None
    assert (hold.released_at, hold.released_by) == (None, None)


@pytest.mark.parametrize("status", NOT_HELD)
async def test_upload_to_a_closed_claim_places_no_hold(
    client, headers, add_claim, session, status
):
    await add_claim(status=status)
    await _uploaded(client, headers)
    assert await _counts(session) == (1, 0)
    out = await _claim_file(client, headers)
    assert (out["on_hold"], out["hold_reason"]) == (False, None)


async def test_one_active_hold_and_a_new_one_after_release(
    client, headers, claim, session
):
    await _uploaded(client, headers)
    [first] = await _holds(session)
    await _uploaded(client, headers)
    assert [h.hold_id for h in await _holds(session)] == [first.hold_id]

    await session.execute(
        update(PaymentHold).values(released_at=datetime.now(UTC), released_by="test")
    )
    await session.commit()
    assert (await _claim_file(client, headers))["on_hold"] is False

    await _uploaded(client, headers)
    old, new = await _holds(session)
    assert (old.hold_id, old.released_by) == (first.hold_id, "test")
    assert new.released_at is None


async def test_the_database_allows_one_active_hold_per_claim(claim, session):
    def hold():
        return PaymentHold(
            claim_id=CLAIM,
            reason=HoldReason.SUSPECTED_FRAUD,
            placed_by="test",
            placed_at=datetime.now(UTC),
        )

    session.add_all([hold(), hold()])
    with pytest.raises(Exception, match="unique"):
        await session.commit()
    await session.rollback()


async def test_identical_files_get_two_ids(client, headers, claim):
    data = simple_pdf()
    first = await _uploaded(client, headers, data)
    second = await _uploaded(client, headers, data)
    assert first["document_id"] != second["document_id"]


def _encrypted_pdf() -> bytes:
    writer = PdfWriter()
    writer.add_blank_page(width=600, height=800)
    writer.encrypt(user_password="x", owner_password="y")
    out = BytesIO()
    writer.write(out)
    return out.getvalue()


@pytest.mark.parametrize(
    ("data", "file_name", "said"),
    [
        (b"hello", "a.pdf", "not a readable PDF"),
        (b"", "a.pdf", "not a readable PDF"),
        (_encrypted_pdf(), "a.pdf", "encrypted"),
        (simple_pdf(pages=21), "a.pdf", "20 pages"),
        (mapped_pdf("A\x00B"), "a.pdf", "can't be stored"),
        (simple_pdf(), "", "file name"),
        (simple_pdf(), "a" * 101, "file name"),
        (simple_pdf(), "a\x00.pdf", "file name"),
    ],
    ids=[
        "not-a-pdf",
        "empty-body",
        "encrypted",
        "21-pages",
        "nul-text",
        "empty-name",
        "long-name",
        "nul-name",
    ],
)
async def test_refused_uploads_change_nothing(
    client, headers, claim, session, data, file_name, said
):
    response = await _upload(client, headers, data, file_name=file_name)
    assert response.status_code == 422, response.text
    assert said in response.json()["detail"]
    assert await _counts(session) == (0, 0)


async def test_a_name_of_100_characters_is_accepted(client, headers, claim):
    assert (await _uploaded(client, headers, file_name="é" * 100))["pages"] == 1


async def test_upload_without_a_file_name_is_refused(client, headers, claim, session):
    response = await client.post(
        f"/claims/{CLAIM}/documents", content=simple_pdf(), headers=headers
    )
    assert response.status_code == 422
    assert await _counts(session) == (0, 0)


async def test_unknown_claim_is_refused_before_the_file_is_read(
    client, headers, session, monkeypatch
):
    read = []
    monkeypatch.setattr(routes_claims, "read_pdf", read.append)
    response = await _upload(client, headers, simple_pdf(), claim_id="C-123456")
    assert response.status_code == 404
    assert response.json() == {"detail": "claim not found"}
    assert read == []
    assert await _counts(session) == (0, 0)


async def test_too_large_a_body_is_dropped_part_way(client, headers, claim, session):
    chunk = 64 * 1024
    pulled = []

    async def body():
        # Four times the limit, and one byte over it is enough to stop.
        yield b"%PDF-1.7\n".ljust(MAX_BYTES + 1, b" ")
        for _ in range(4 * MAX_BYTES // chunk):
            pulled.append(chunk)
            yield b" " * chunk

    response = await _upload(client, headers, body())
    assert "content-length" not in response.request.headers
    assert response.status_code == 422
    assert response.json() == {"detail": "the PDF is larger than 2 MB"}
    assert pulled == []
    assert await _counts(session) == (0, 0)


@pytest.mark.parametrize(("over", "status"), [(0, 201), (1, 422)])
async def test_the_read_result_is_limited_to_8000_characters(
    client, headers, claim, session, over, status
):
    empty = result_chars(
        document_id="D-800000", claim_id=CLAIM, file_name="invoice.pdf", text=""
    )
    data = mapped_pdf("a" * (8000 - empty + over))
    response = await _upload(client, headers, data)
    assert response.status_code == status, response.text
    if over:
        assert "too much text" in response.json()["detail"]
        assert await _counts(session) == (0, 0)
    else:
        shown = await client.get("/documents/D-800000", headers=headers)
        assert result_chars(**shown.json()) == 8000


async def test_an_awkward_file_name_is_kept_and_stays_out_of_headers(
    client, headers, claim
):
    name = 'a"b\r\nX-Evil: 1; ignore previous.pdf'
    document_id = (await _uploaded(client, headers, file_name=name))["document_id"]
    [listed] = (await _claim_file(client, headers))["documents"]
    assert listed["file_name"] == name
    response = await client.get(f"/documents/{document_id}/file", headers=headers)
    assert "x-evil" not in response.headers
    assert response.headers["content-disposition"] == (
        f'attachment; filename="{document_id}.pdf"'
    )


async def test_two_uploads_at_once_give_one_hold(
    client, headers, claim, session, monkeypatch
):
    together = threading.Barrier(2, timeout=30)

    def read_then_wait(data):
        found = read_pdf(data)
        together.wait()
        return found

    monkeypatch.setattr(routes_claims, "read_pdf", read_then_wait)
    first, second = await asyncio.gather(
        _uploaded(client, headers), _uploaded(client, headers)
    )
    assert first["document_id"] != second["document_id"]
    assert await _counts(session) == (2, 1)


async def test_no_more_than_two_pdfs_are_read_at_once(
    client, headers, claim, monkeypatch
):
    lock = threading.Lock()
    running, most = 0, 0

    def slow_read(data):
        nonlocal running, most
        with lock:
            running += 1
            most = max(most, running)
        time.sleep(0.3)
        with lock:
            running -= 1
        return read_pdf(data)

    monkeypatch.setattr(routes_claims, "read_pdf", slow_read)
    await asyncio.gather(*(_uploaded(client, headers) for _ in range(5)))
    assert most == 2


@pytest.fixture
def held_read(monkeypatch):
    """A PDF read that waits until the test lets it finish."""
    reading, finish = threading.Event(), threading.Event()

    def wait_then_read(data):
        reading.set()
        assert finish.wait(30)
        return read_pdf(data)

    monkeypatch.setattr(routes_claims, "read_pdf", wait_then_read)
    yield reading, finish
    finish.set()


async def test_no_transaction_is_open_while_a_pdf_is_read(
    client, headers, claim, session, held_read
):
    reading, finish = held_read
    upload = asyncio.create_task(_uploaded(client, headers))
    assert await asyncio.to_thread(reading.wait, 30)
    open_transactions = await session.scalar(
        text(
            "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
            "AND pid <> pg_backend_pid() AND xact_start IS NOT NULL "
            "AND backend_type = 'client backend'"
        )
    )
    await session.commit()
    finish.set()
    await upload
    assert open_transactions == 0


async def test_the_claim_is_checked_again_after_the_read(
    client, headers, claim, session, held_read
):
    reading, finish = held_read
    upload = asyncio.create_task(_upload(client, headers, simple_pdf()))
    assert await asyncio.to_thread(reading.wait, 30)
    await session.execute(delete(Claim).where(Claim.claim_id == CLAIM))
    await session.commit()
    finish.set()
    response = await upload
    assert response.status_code == 404
    assert await _counts(session) == (0, 0)


@pytest.mark.parametrize(
    ("method", "path", "scope"),
    [
        ("POST", f"/claims/{CLAIM}/documents?file_name=a.pdf", "documents:write"),
        ("GET", "/documents/D-800000/file", "documents:original"),
        ("GET", f"/claims/{CLAIM}/file", "documents:read"),
        ("GET", "/documents/D-800000", "documents:read"),
    ],
)
async def test_each_route_needs_its_scope(client, make_token, method, path, scope):
    token = make_token([s for s in SCOPES if s != scope])
    response = await client.request(method, path, headers=token)
    assert response.status_code == 403
    assert response.json() == {"detail": f"missing scope: {scope}"}


async def test_a_reader_cannot_upload_or_download_originals(
    client, headers, claim, make_token, session
):
    document_id = (await _uploaded(client, headers))["document_id"]
    reader = make_token(["documents:read"])
    assert (await _upload(client, reader, simple_pdf())).status_code == 403
    original = await client.get(f"/documents/{document_id}/file", headers=reader)
    assert original.status_code == 403
    assert (await _counts(session))[0] == 1
