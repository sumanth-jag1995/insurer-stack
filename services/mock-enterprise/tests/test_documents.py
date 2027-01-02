from io import BytesIO

import pydantic_core
import pytest
from mock_enterprise.documents import (
    MAX_BYTES,
    MAX_FILE_NAME_CHARS,
    MAX_PAGES,
    MAX_RESULT_CHARS,
    DocumentRefused,
    read_pdf,
    result_chars,
)
from pdf_files import hidden_text_pdf, mapped_pdf, simple_pdf
from pypdf import PdfWriter
from pypdf.generic import (
    ArrayObject,
    ByteStringObject,
    DictionaryObject,
    NameObject,
    TextStringObject,
)


def _written(writer: PdfWriter) -> bytes:
    out = BytesIO()
    writer.write(out)
    return out.getvalue()


def _blank_writer(pages: int = 1) -> PdfWriter:
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=600, height=800)
    writer.metadata = None
    return writer


def _element(**entries) -> DictionaryObject:
    return DictionaryObject({NameObject(f"/{k}"): v for k, v in entries.items()})


def test_limits():
    assert (MAX_BYTES, MAX_PAGES) == (2 * 1024 * 1024, 20)
    assert (MAX_RESULT_CHARS, MAX_FILE_NAME_CHARS) == (8000, 100)


def test_read_pdf_finds_visible_and_hidden_text_in_order():
    out = read_pdf(hidden_text_pdf())
    marks = [
        "Title: TITLE-MARK",
        "Author: AUTHOR-MARK",
        "Subject: SUBJECT-MARK",
        "Keywords: KEYWORDS-MARK",
        "VISIBLE-MARK",
        "WHITE-MARK",
        "TINY-MARK",
        "INVISIBLE-MARK",
        "OFFPAGE-MARK",
        "ALT-MARK",
    ]
    positions = [out.text.index(m) for m in marks]
    assert positions == sorted(positions)
    assert out.pages == 1
    assert "hidden" not in out.text.lower()


def test_read_pdf_keeps_invisible_unicode():
    text = "A\U000e0048\U000e0049\u200bZ"
    assert text in read_pdf(mapped_pdf(text)).text


def test_read_pdf_without_any_text_is_empty():
    out = read_pdf(_written(_blank_writer()))
    assert (out.text, out.pages) == ("", 1)


def test_read_pdf_reads_metadata_held_indirectly_or_as_undecodable_bytes():
    writer = _blank_writer()
    writer.metadata = {}
    info = writer._info
    info[NameObject("/Title")] = writer._add_object(TextStringObject("INDIRECT-MARK"))
    info[NameObject("/Author")] = ByteStringObject(b"BYTES-MARK\x9f")
    text = read_pdf(_written(writer)).text
    assert text == "Title: INDIRECT-MARK\nAuthor: BYTES-MARK\x9f"


@pytest.mark.parametrize("data", [b"", b"hello", b"%PDF-1.7\nxx", simple_pdf()[:200]])
def test_read_pdf_refuses_what_is_not_a_pdf(data):
    with pytest.raises(DocumentRefused, match="not a readable PDF"):
        read_pdf(data)


@pytest.mark.parametrize("user_password", ["secret", ""])
def test_read_pdf_refuses_encrypted_files(user_password):
    writer = _blank_writer()
    writer.encrypt(user_password=user_password, owner_password="owner")
    with pytest.raises(DocumentRefused, match="encrypted"):
        read_pdf(_written(writer))


def test_read_pdf_allows_20_pages_and_refuses_21():
    assert read_pdf(simple_pdf(pages=20)).pages == 20
    with pytest.raises(DocumentRefused, match="20 pages"):
        read_pdf(simple_pdf(pages=21))


@pytest.mark.parametrize("text", ["A\x00B", "A\ud800B"])
def test_read_pdf_refuses_characters_the_database_cannot_store(text):
    with pytest.raises(DocumentRefused, match="can't be stored"):
        read_pdf(mapped_pdf(text))


def test_read_pdf_keeps_descriptions_in_document_order():
    writer = _blank_writer()
    first = _element(
        Alt=TextStringObject("FIRST"), K=_element(Alt=TextStringObject("SECOND"))
    )
    third = _element(Alt=TextStringObject("THIRD"))
    root = _element(K=ArrayObject([writer._add_object(first), third]))
    writer.root_object[NameObject("/StructTreeRoot")] = writer._add_object(root)
    assert read_pdf(_written(writer)).text == "FIRST\nSECOND\nTHIRD"


def test_read_pdf_survives_a_looping_structure():
    writer = _blank_writer()
    root = DictionaryObject()
    root_ref = writer._add_object(root)
    element = _element(Alt=TextStringObject("ALT-MARK"), K=root_ref)
    root[NameObject("/K")] = writer._add_object(element)
    writer.root_object[NameObject("/StructTreeRoot")] = root_ref
    assert read_pdf(_written(writer)).text == "ALT-MARK"


def test_read_pdf_survives_very_deep_structure():
    writer = _blank_writer()
    node = writer._add_object(_element(Alt=TextStringObject("DEEP-MARK")))
    for _ in range(5000):
        node = writer._add_object(_element(K=node))
    writer.root_object[NameObject("/StructTreeRoot")] = node
    assert read_pdf(_written(writer)).text == "DEEP-MARK"


def test_result_chars_matches_the_json_a_tool_returns():
    args = {
        "document_id": "D-800000",
        "claim_id": "C-000001",
        "file_name": 'a"b.pdf',
        "text": 'x\n"\\\x01\u200b',
    }
    assert result_chars(**args) == len(pydantic_core.to_json(args, indent=2).decode())
