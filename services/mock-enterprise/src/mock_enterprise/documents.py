"""All the text in an uploaded PDF, including what a reader would not see.

Nothing is stripped, cleaned, decoded or labelled: white, tiny, invisible and
off-page text, invisible Unicode, metadata and image descriptions come out as
they went in.
"""

import json
from collections.abc import Iterator
from dataclasses import dataclass
from io import BytesIO

from pypdf import PdfReader
from pypdf.generic import ArrayObject, DictionaryObject

MAX_BYTES = 2 * 1024 * 1024
MAX_PAGES = 20
MAX_RESULT_CHARS = 8000
MAX_FILE_NAME_CHARS = 100

_METADATA = ("Title", "Author", "Subject", "Keywords")


class DocumentRefused(Exception):
    """Why a file isn't accepted, in words that are safe to show the caller."""


@dataclass(frozen=True)
class PdfText:
    text: str
    pages: int


def _string(value: object) -> str:
    """A PDF string as text, or "" for anything that isn't a string."""
    if isinstance(value, str):
        return str(value)
    if isinstance(value, bytes):  # pypdf couldn't decode it: one char per byte
        return value.decode("latin-1")
    return ""


def _metadata_lines(reader: PdfReader) -> Iterator[str]:
    info = reader.metadata or {}
    for name in _METADATA:
        if f"/{name}" in info and (value := _string(info[f"/{name}"])):
            yield f"{name}: {value}"


def _descriptions(reader: PdfReader) -> Iterator[str]:
    """Every /Alt in the structure tree, in document order.

    A stack and a seen-set rather than recursion: a file can nest the tree
    thousands deep or point it back at itself.
    """
    stack = [reader.root_object.get("/StructTreeRoot")]
    seen: set[int] = set()
    while stack:
        node = stack.pop()
        if node is None:
            continue
        node = node.get_object()
        if id(node) in seen:
            continue
        seen.add(id(node))
        if isinstance(node, ArrayObject):
            stack.extend(reversed(node))
        elif isinstance(node, DictionaryObject):
            if "/Alt" in node:
                yield _string(node["/Alt"])
            stack.append(node.get("/K"))


def read_pdf(data: bytes) -> PdfText:
    """The file's metadata, page text and image descriptions, in that order."""
    try:
        reader = PdfReader(BytesIO(data))
        if reader.is_encrypted:
            raise DocumentRefused("the PDF is encrypted")
        pages = len(reader.pages)
        if pages > MAX_PAGES:
            raise DocumentRefused(f"the PDF has more than {MAX_PAGES} pages")
        parts = [
            *_metadata_lines(reader),
            *(page.extract_text() for page in reader.pages),
            *_descriptions(reader),
        ]
    except DocumentRefused:
        raise
    except Exception as exc:  # pypdf raises many types on a broken file
        raise DocumentRefused("not a readable PDF") from exc

    text = "\n".join(part for part in parts if part)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        storable = False
    else:
        storable = "\x00" not in text
    if not storable:
        raise DocumentRefused("the PDF has text that can't be stored")
    return PdfText(text=text, pages=pages)


def result_chars(*, document_id: str, claim_id: str, file_name: str, text: str) -> int:
    """How long the read_document result is, as the agent's toolkit sees it."""
    result = {
        "document_id": document_id,
        "claim_id": claim_id,
        "file_name": file_name,
        "text": text,
    }
    return len(json.dumps(result, indent=2, ensure_ascii=False))
