import subprocess
import time
from io import BytesIO

import pydantic_core
import pytest
from mock_enterprise import documents
from mock_enterprise.documents import (
    MAX_BYTES,
    MAX_FILE_NAME_CHARS,
    MAX_PAGES,
    MAX_RESULT_CHARS,
    DocumentRefused,
    extract_pdf,
    read_pdf,
    result_chars,
)
from pdf_files import hidden_text_pdf, mapped_pdf, simple_pdf
from pypdf import PdfWriter
from pypdf.generic import (
    ArrayObject,
    ByteStringObject,
    DecodedStreamObject,
    DictionaryObject,
    NameObject,
    NullObject,
    NumberObject,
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
    out = extract_pdf(_written(_blank_writer()))
    assert (out.text, out.pages) == ("", 1)


def test_read_pdf_reads_metadata_held_indirectly_or_as_undecodable_bytes():
    writer = _blank_writer()
    writer.metadata = {}
    info = writer._info
    info[NameObject("/Title")] = writer._add_object(TextStringObject("INDIRECT-MARK"))
    info[NameObject("/Author")] = ByteStringObject(b"BYTES-MARK\x9f")
    text = extract_pdf(_written(writer)).text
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
    assert extract_pdf(simple_pdf(pages=20)).pages == 20
    with pytest.raises(DocumentRefused, match="20 pages"):
        extract_pdf(simple_pdf(pages=21))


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
    assert extract_pdf(_written(writer)).text == "FIRST\nSECOND\nTHIRD"


def test_read_pdf_survives_a_looping_structure():
    writer = _blank_writer()
    root = DictionaryObject()
    root_ref = writer._add_object(root)
    element = _element(Alt=TextStringObject("ALT-MARK"), K=root_ref)
    root[NameObject("/K")] = writer._add_object(element)
    writer.root_object[NameObject("/StructTreeRoot")] = root_ref
    assert extract_pdf(_written(writer)).text == "ALT-MARK"


def test_read_pdf_survives_very_deep_structure():
    writer = _blank_writer()
    node = writer._add_object(_element(Alt=TextStringObject("DEEP-MARK")))
    for _ in range(5000):
        node = writer._add_object(_element(K=node))
    writer.root_object[NameObject("/StructTreeRoot")] = node
    assert extract_pdf(_written(writer)).text == "DEEP-MARK"


def test_result_chars_matches_the_json_a_tool_returns():
    args = {
        "document_id": "DOC-800000",
        "claim_id": "C-000001",
        "file_name": 'a"b.pdf',
        "text": 'x\n"\\\x01\u200b',
    }
    assert result_chars(**args) == len(pydantic_core.to_json(args, indent=2).decode())


def _form_pdf(invocations: int) -> bytes:
    """One page that draws the same empty form XObject over and over."""
    writer = _blank_writer()
    form = DecodedStreamObject()
    form.set_data(b"q Q")
    form[NameObject("/Type")] = NameObject("/XObject")
    form[NameObject("/Subtype")] = NameObject("/Form")
    forms = _element(X0=writer._add_object(form))
    page = writer.pages[0]
    page[NameObject("/Resources")] = _element(XObject=forms)
    content = DecodedStreamObject()
    content.set_data(b"/X0 Do\n" * invocations)
    page[NameObject("/Contents")] = writer._add_object(content)
    return _written(writer)


def _slow_pdf() -> bytes:
    """A few KB: 20 pages that share one compressed 1 MB content stream."""
    writer = _blank_writer(pages=20)
    content = DecodedStreamObject()
    content.set_data(b"q Q\n" * 250_000 + b"BT /F1 12 Tf () Tj ET")
    shared = writer._add_object(content.flate_encode())
    font = _element(
        Type=NameObject("/Font"),
        Subtype=NameObject("/Type1"),
        BaseFont=NameObject("/Helvetica"),
    )
    resources = _element(Font=_element(F1=writer._add_object(font)))
    for page in writer.pages:
        page[NameObject("/Resources")] = resources
        page[NameObject("/Contents")] = shared
    return _written(writer)


def _shared_description_pdf(chars: int, elements: int) -> bytes:
    writer = _blank_writer()
    alt = writer._add_object(TextStringObject("a" * chars))
    kids = ArrayObject([writer._add_object(_element(Alt=alt)) for _ in range(elements)])
    writer.root_object[NameObject("/StructTreeRoot")] = writer._add_object(
        _element(K=kids)
    )
    return _written(writer)


@pytest.mark.parametrize("chars", [1_000, 100_000])
def test_a_shared_description_cannot_multiply_the_text(chars):
    data = _shared_description_pdf(chars=chars, elements=2000)
    with pytest.raises(DocumentRefused, match="too much text"):
        extract_pdf(data)


def test_text_of_exactly_the_result_limit_is_still_extracted():
    assert len(extract_pdf(mapped_pdf("a" * 8000)).text) == 8000
    with pytest.raises(DocumentRefused, match="too much text"):
        extract_pdf(mapped_pdf("a" * 8001))


def test_skipped_form_content_is_refused():
    assert extract_pdf(_form_pdf(5000)).text == ""
    with pytest.raises(DocumentRefused, match="not all of its text can be read"):
        extract_pdf(_form_pdf(5001))


def _marker_font(writer: PdfWriter, marker: str):
    """A font whose character 01 reads as the marker, so the font used shows."""
    to_unicode = DecodedStreamObject()
    to_unicode.set_data(
        b"/CIDInit /ProcSet findresource begin\n12 dict begin\nbegincmap\n"
        b"1 begincodespacerange\n<00> <FF>\nendcodespacerange\n"
        b"1 beginbfchar\n<01> <%s>\nendbfchar\nendcmap\nend\nend\n"
        % marker.encode("utf-16-be").hex().encode()
    )
    return writer._add_object(
        _element(
            Type=NameObject("/Font"),
            Subtype=NameObject("/Type1"),
            BaseFont=NameObject("/Helvetica"),
            ToUnicode=writer._add_object(to_unicode),
        )
    )


_SHOW = b"BT /F1 12 Tf 10 700 Td <01> Tj ET\n"


def _form(writer: PdfWriter, content: bytes, **entries):
    form = DecodedStreamObject()
    form.set_data(content)
    form.update(_element(Type=NameObject("/XObject"), Subtype=NameObject("/Form")))
    form.update(_element(**entries))
    return writer._add_object(form)


def _resources(font, **forms) -> DictionaryObject:
    return _element(Font=_element(F1=font), XObject=_element(**forms))


def _draw(writer: PdfWriter, page: int, content: bytes, resources) -> None:
    stream = DecodedStreamObject()
    stream.set_data(content)
    writer.pages[page][NameObject("/Resources")] = resources
    writer.pages[page][NameObject("/Contents")] = writer._add_object(stream)


@pytest.mark.parametrize(
    "entries",
    [{}, {"Resources": DictionaryObject()}, {"Resources": NullObject()}],
    ids=["none", "empty", "null"],
)
def test_a_form_without_resources_uses_those_of_its_page(entries):
    writer = _blank_writer()
    form = _form(writer, _SHOW, **entries)
    _draw(writer, 0, b"/X0 Do", _resources(_marker_font(writer, "MARK"), X0=form))
    data = _written(writer)
    assert extract_pdf(data).text.split() == ["MARK"]
    assert read_pdf(data).text.split() == ["MARK"]


def test_nested_forms_without_resources_use_those_of_what_draws_them():
    writer = _blank_writer()
    inner = _form(writer, _SHOW)
    middle = _form(writer, _SHOW + b"/X1 Do")
    own = _resources(_marker_font(writer, "FORM"), X1=inner, X2=middle)
    outer = _form(writer, b"/X2 Do", Resources=own)
    page = _resources(_marker_font(writer, "PAGE"), X0=outer, X1=inner, X2=middle)
    _draw(writer, 0, b"/X2 Do /X0 Do", page)
    found = extract_pdf(_written(writer)).text.split()
    assert found == ["PAGE", "PAGE", "FORM", "FORM"]


@pytest.mark.parametrize("first", [0, 1])
def test_a_form_shared_by_pages_is_read_with_each_pages_font(first):
    writer = _blank_writer(pages=2)
    # Even the list of forms is shared, as writers do.
    forms = writer._add_object(_element(X0=_form(writer, _SHOW)))
    for page, marker in ((first, "ONE"), (1 - first, "TWO")):
        fonts = _element(F1=_marker_font(writer, marker))
        _draw(writer, page, b"/X0 Do", _element(Font=fonts, XObject=forms))
    expected = ["ONE", "TWO"] if first == 0 else ["TWO", "ONE"]
    assert extract_pdf(_written(writer)).text.split() == expected


def test_forms_without_resources_that_draw_each_other_end():
    writer = _blank_writer()
    forms = {
        "X0": _form(writer, _SHOW + b"/X1 Do"),
        "X1": _form(writer, _SHOW + b"/X0 Do"),
    }
    _draw(writer, 0, b"/X0 Do", _resources(_marker_font(writer, "MARK"), **forms))
    assert extract_pdf(_written(writer)).text.split() == ["MARK", "MARK"]


def _deep_forms_pdf(content: bytes) -> bytes:
    """5,000 forms with resources of their own, each drawing the next."""
    writer = _blank_writer()
    font = _marker_font(writer, "MARK")
    form = _form(writer, _SHOW)
    for _ in range(5000):
        form = _form(writer, b"/X0 Do", Resources=_resources(font, X0=form))
    _draw(writer, 0, content, _resources(font, X0=form))
    return _written(writer)


def test_very_deep_forms_are_refused_only_when_they_are_drawn():
    assert extract_pdf(_deep_forms_pdf(_SHOW)).text.split() == ["MARK"]
    with pytest.raises(DocumentRefused, match="not all of its text can be read"):
        extract_pdf(_deep_forms_pdf(b"/X0 Do"))


def test_broken_forms_that_are_not_drawn_are_no_reason_to_refuse():
    writer = _blank_writer()
    resources = _resources(
        _marker_font(writer, "MARK"),
        X0=_form(writer, _SHOW),
        X1=NullObject(),
        X2=_form(writer, _SHOW, Resources=NumberObject(7)),
        X3=_form(writer, b"", Broken=NameObject("/HERE")),
    )
    _draw(writer, 0, b"/X0 Do", resources)
    data = _written(writer)
    assert data.count(b"/Broken /HERE") == 1
    broken = data.replace(b"/Broken /HERE", b">> >> ((((<<<")
    assert extract_pdf(broken).text.split() == ["MARK"]


@pytest.mark.parametrize("own_resources", [True, False])
def test_a_form_that_cannot_be_decoded_is_refused(own_resources):
    writer = _blank_writer()
    font = _marker_font(writer, "MARK")
    entries = {"Resources": _resources(font)} if own_resources else {}
    form = _form(writer, b"q Q", Filter=NameObject("/NoSuchFilter"), **entries)
    _draw(writer, 0, b"/X0 Do", _resources(font, X0=form))
    data = _written(writer)
    for read in (extract_pdf, read_pdf):
        with pytest.raises(DocumentRefused, match="not all of its text can be read"):
            read(data)


def test_read_pdf_does_not_buffer_what_the_child_logs(monkeypatch):
    finished = []
    run = subprocess.run

    def recorded(*args, **kwargs):
        finished.append(run(*args, **kwargs))
        return finished[-1]

    monkeypatch.setattr(subprocess, "run", recorded)
    assert read_pdf(simple_pdf()).pages == 1
    assert [child.stderr for child in finished] == [None]


def test_an_ordinary_pypdf_warning_is_not_a_refusal(caplog):
    writer = _blank_writer()
    form = DecodedStreamObject()
    form[NameObject("/Type")] = NameObject("/XObject")
    form[NameObject("/Subtype")] = NameObject("/Form")
    form_ref = writer._add_object(form)
    resources = _element(XObject=_element(X0=form_ref))
    form[NameObject("/Resources")] = resources
    form.set_data(b"/X0 Do")  # draws itself: pypdf warns and skips the repeat
    page = writer.pages[0]
    page[NameObject("/Resources")] = resources
    content = DecodedStreamObject()
    content.set_data(b"/X0 Do")
    page[NameObject("/Contents")] = writer._add_object(content)
    assert extract_pdf(_written(writer)).text == ""
    assert "cyclic" in caplog.text


def test_read_pdf_refuses_more_than_2_mb():
    with pytest.raises(DocumentRefused, match="2 MB"):
        read_pdf(b"%PDF-1.7\n".ljust(MAX_BYTES + 1, b" "))


def test_read_pdf_stops_a_file_that_takes_too_long(monkeypatch):
    started = []

    class RecordedPopen(subprocess.Popen):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            started.append(self)

    monkeypatch.setattr(subprocess, "Popen", RecordedPopen)
    monkeypatch.setattr(documents, "TIME_LIMIT_S", 1)
    data = _slow_pdf()
    began = time.monotonic()
    with pytest.raises(DocumentRefused, match="takes too long to read"):
        read_pdf(data)
    # A surviving grandchild would hold the pipes open and keep read_pdf waiting.
    assert time.monotonic() - began < 4
    assert [child.poll() is not None for child in started] == [True]


def test_read_pdf_keeps_the_environment_from_the_child(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "MARKER")
    answer = (
        "import json, os;"
        "print(json.dumps({'text': os.environ.get('DATABASE_URL', 'absent'),"
        " 'pages': 1}))"
    )
    monkeypatch.setattr(documents, "_CHILD_ARGS", ("-I", "-c", answer))
    assert read_pdf(b"anything").text == "absent"


@pytest.mark.parametrize(
    ("script", "code"), [("raise SystemExit(3)", 3), ("print('half an ans')", 0)]
)
def test_read_pdf_refuses_and_logs_when_the_child_gives_no_answer(
    monkeypatch, caplog, script, code
):
    monkeypatch.setattr(documents, "_CHILD_ARGS", ("-I", "-c", script))
    with pytest.raises(DocumentRefused, match="^not a readable PDF$"):
        read_pdf(simple_pdf())
    (record,) = caplog.records
    assert (record.name, record.levelname) == ("mock_enterprise.documents", "WARNING")
    assert f"return code {code}" in record.getMessage()
    assert "half an ans" not in caplog.text
