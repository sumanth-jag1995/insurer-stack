"""All the text in an uploaded PDF, including what a reader would not see.

Nothing is stripped, cleaned, decoded or labelled: white, tiny, invisible and
off-page text, invisible Unicode, metadata and image descriptions come out as
they went in.

A small file can cost pypdf a great deal of time or memory, and a thread can't
be stopped, so read_pdf does the work in a child process that it can kill. Run
as `python -m mock_enterprise.documents`, this module is that child.
"""

import json
import logging
import os
import subprocess
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from copy import copy
from dataclasses import asdict, dataclass
from io import BytesIO
from itertools import chain

from pypdf import PdfReader
from pypdf.generic import ArrayObject, DictionaryObject, NameObject

logger = logging.getLogger(__name__)

MAX_BYTES = 2 * 1024 * 1024
MAX_PAGES = 20
MAX_RESULT_CHARS = 8000
MAX_FILE_NAME_CHARS = 100
TIME_LIMIT_S = 10
MEMORY_LIMIT_BYTES = 512 * 1024 * 1024

_METADATA = ("Title", "Author", "Subject", "Keywords")
_UNREADABLE = "not a readable PDF"
_CHILD_ARGS = ("-I", "-m", "mock_enterprise.documents")
# All the child gets: nothing with a password or key in it. Windows needs these.
_CHILD_ENV = ("SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "TEMP", "TMP")
# What pypdf logs, and nothing more, when it leaves a form's text out.
_SKIPPED_FORM = ("further form content is skipped", "Impossible to decode XFormObject")


class DocumentRefused(Exception):
    """Why a file isn't accepted, in words that are safe to show the caller."""


def storable(text: str) -> bool:
    """Whether the database can hold it: no NUL and no lone surrogate."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return "\x00" not in text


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


class _SkippedForms(logging.Handler):
    """Notices pypdf saying, only in its log, that it left out page content."""

    def __init__(self) -> None:
        super().__init__()
        self.thread = threading.get_ident()
        self.seen = False

    def emit(self, record: logging.LogRecord) -> None:
        if record.thread == self.thread:
            self.seen |= any(said in str(record.msg) for said in _SKIPPED_FORM)


@contextmanager
def _watching_for_skipped_forms() -> Iterator[_SkippedForms]:
    pypdf_logger = logging.getLogger("pypdf._page")
    handler = _SkippedForms()
    pypdf_logger.addHandler(handler)
    try:
        yield handler
    finally:
        pypdf_logger.removeHandler(handler)


def _entry(holder: DictionaryObject, key: str) -> object:
    """The value under a key, or None if it is missing or can't be read."""
    try:
        return holder[key]
    except Exception:  # noqa: BLE001  # a broken form matters only if it is drawn
        return None


def _lend_resources(page: DictionaryObject, done: dict[int, DictionaryObject]) -> None:
    """Give forms without resources those of the page or form that draws them.

    Viewers do the same, but pypdf returns no text for such a form and doesn't
    say so. Each set of resources gets its own copy of the form, so a form that
    is drawn from several places is read with the right fonts in each.

    ``done`` holds the resources already seen in this file, by id. It keeps the
    objects too, so that no id is used again. A stack rather than recursion:
    forms can be nested thousands deep or draw each other.
    """
    stack = [_entry(page, "/Resources")]
    while stack:
        resources = stack.pop()
        if not isinstance(resources, DictionaryObject) or id(resources) in done:
            continue
        done[id(resources)] = resources
        forms = _entry(resources, "/XObject")
        if not isinstance(forms, DictionaryObject):
            continue
        lent = copy(forms)
        copies: dict[int, DictionaryObject] = {}
        for name in forms:
            form = _entry(forms, name)
            if not isinstance(form, DictionaryObject):
                continue
            if _entry(form, "/Subtype") != "/Form":
                continue
            own = _entry(form, "/Resources")
            if own and isinstance(own, DictionaryObject):
                stack.append(own)
                continue
            if id(form) not in copies:
                copies[id(form)] = copy(form)
                copies[id(form)][NameObject("/Resources")] = resources
            lent[name] = copies[id(form)]
        if copies:
            resources[NameObject("/XObject")] = lent


def _page_texts(reader: PdfReader) -> Iterator[str]:
    done: dict[int, DictionaryObject] = {}
    for page in reader.pages:
        _lend_resources(page, done)
        with _watching_for_skipped_forms() as skipped:
            text = page.extract_text()
        if skipped.seen:
            raise DocumentRefused("not all of its text can be read")
        yield text


def extract_pdf(data: bytes) -> PdfText:
    """read_pdf's work, in this process and with no limit on time or memory.

    Only for files we made ourselves. Anything uploaded goes through read_pdf.
    """
    found: list[str] = []
    length = 0
    try:
        reader = PdfReader(BytesIO(data))
        if reader.is_encrypted:
            raise DocumentRefused("the PDF is encrypted")
        pages = len(reader.pages)
        if pages > MAX_PAGES:
            raise DocumentRefused(f"the PDF has more than {MAX_PAGES} pages")
        parts = chain(
            _metadata_lines(reader), _page_texts(reader), _descriptions(reader)
        )
        for part in parts:
            if not part:
                continue
            # Counted as they arrive: one string can be repeated without end.
            length += len(part) + bool(found)
            if length > MAX_RESULT_CHARS:
                raise DocumentRefused("the PDF has too much text")
            found.append(part)
    except DocumentRefused:
        raise
    except Exception as exc:  # pypdf raises many types on a broken file
        raise DocumentRefused(_UNREADABLE) from exc

    text = "\n".join(found)
    if not storable(text):
        raise DocumentRefused("the PDF has text that can't be stored")
    return PdfText(text=text, pages=pages)


def read_pdf(data: bytes) -> PdfText:
    """The file's metadata, page text and image descriptions, in that order.

    Safe to call from a worker thread. The child is killed after TIME_LIMIT_S.
    """
    if len(data) > MAX_BYTES:
        raise DocumentRefused("the PDF is larger than 2 MB")
    try:
        # run() kills the child and waits for it before raising.
        child = subprocess.run(
            [sys.executable, *_CHILD_ARGS],
            input=data,
            check=False,  # a child that failed gave no answer, seen below
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,  # pypdf's warnings: unread, and unbounded
            timeout=TIME_LIMIT_S,
            env={k: os.environ[k] for k in _CHILD_ENV if k in os.environ},
        )
    except subprocess.TimeoutExpired:
        raise DocumentRefused("the PDF takes too long to read") from None
    try:
        answer = json.loads(child.stdout)
        if "refused" in answer:
            raise DocumentRefused(answer["refused"])
        return PdfText(text=answer["text"], pages=answer["pages"])
    except (ValueError, KeyError, TypeError):  # it died before answering
        # Only the return code: the child's output could hold document text.
        logger.warning(
            "the process reading a PDF gave no answer, return code %d",
            child.returncode,
        )
        raise DocumentRefused(_UNREADABLE) from None


def result_chars(*, document_id: str, claim_id: str, file_name: str, text: str) -> int:
    """How long the read_document result is, as the agent's toolkit sees it."""
    result = {
        "document_id": document_id,
        "claim_id": claim_id,
        "file_name": file_name,
        "text": text,
    }
    return len(json.dumps(result, indent=2, ensure_ascii=False))


def _limit_memory() -> None:
    """Cap this process, where the system allows it. Linux does; Windows can't."""
    try:
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (MEMORY_LIMIT_BYTES,) * 2)
    except (ImportError, OSError, ValueError):
        pass


def _main() -> None:
    """The child: a PDF on stdin, one line of JSON on stdout."""
    _limit_memory()
    try:
        answer = asdict(extract_pdf(sys.stdin.buffer.read()))
    except DocumentRefused as exc:
        answer = {"refused": str(exc)}
    print(json.dumps(answer))  # ASCII only, so any character survives the trip


if __name__ == "__main__":
    _main()
