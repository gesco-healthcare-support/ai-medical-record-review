"""A record put together from the files it arrived in.

Records reach the office as several files - the advocacy letter, the declaration, the medical index,
the medical records and depositions, the proof of service, the internal email they came with - and
the office used to join them in Adobe Acrobat before uploading one PDF. How they are split is not
consistent: sometimes everything is one PDF, sometimes one file per source, sometimes only the
letter or the depositions are apart.

The web app now does that step. Each file is sent on its own as the uploader adds it
(``POST /api/documents/combine/files``): it is kept for a while in the uploader's staging folder
(``new_staged_path``), its pages are counted, and its first page is read - the text the PDF
carries, else one OCR pass - to tell what kind of file it is (``guess_kind``). The list is then kept
in the office's order whatever order the files were added in, so the order does not depend on the
uploader. Once the patient's details are given, ``POST /api/documents/combine`` joins the staged
files (``combine``) into the record's PDF. That joined file is the raw record: read and identified
like any other upload, and downloadable as it is for the office's backup.

Since 2026-11-26 this is the web app's ONLY upload ("Upload records"; the office's answer): a record
that came as one file goes through the same form, so the patient, the dates and the billing sheet
are given for every record. One file is not joined to anything: it is stored as it is, and the web
app sends it as the medical records, so every page is counted. Each file's fingerprint is kept
with its part of the record (``Part.sha256``), so a later upload of the same file is recognised.

The order (``KINDS``) is the office's own guideline (2026-11-18, confirmed 2026-11-19): advocacy
letter, declaration, medical index (the sender's list of the records in the file), medical records
with their depositions, proof of service, internal email; an envelope last. The finished records
already on the live box were put together differently (the office's cover sheet first, then the
email; measured 2026-11-18): the cover sheet is no longer used and the guideline replaces that
order. The uploader can still change a kind or move a file; the server joins the files in the order
it is sent.

The uploader also says who sent the records (``PARTIES``, one party per record) and the date of the
appointment: neither is reliably on the letter, and sometimes there is no letter.

The record's file name is built the way the office names its files - ``Last_First-ID-MMDDYYYY`` (the
date the records were received), 647 of 703 live file names - so ``patient_ids.from_filename`` reads
the ID back from it.

STAGED FILES ARE PATIENT DATA AT REST: ``<upload folder>/<account>/staged/<token>.pdf``, named by a
random token, never by the patient. A file is deleted when its record is put together, when the
uploader removes it or closes the dialog, and otherwise by ``sweep`` after ``STAGED_HOURS``.

Nothing here logs a file name, a patient field or page text: they are patient data.
"""

import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import pymupdf

from app.config import get_settings
from app.services.llm import TextPart, provider_for_stage
from app.services.pdf_join import insert_pages
from app.services.ocr import extract_text_from_selected_pages

logger = logging.getLogger(__name__)

# The kinds of file, in the order a record is put together. The labels are the web app's.
KINDS: tuple[str, ...] = (
    "advocacy_letter",
    "declaration",
    "medical_index",
    "records",
    "proof_of_service",
    "email",
    "envelope",
)
KIND_LABELS: dict[str, str] = {
    "advocacy_letter": "Advocacy letter",
    "declaration": "Declaration",
    "medical_index": "Medical index",
    "records": "Medical records",
    "proof_of_service": "Proof of service",
    "email": "Internal email",
    "envelope": "Envelope",
}

# Who sent the records: the four rows of the office's billing sheet, one per record.
PARTIES: tuple[str, ...] = ("defense", "applicant", "insurance", "copy_service")
PARTY_LABELS: dict[str, str] = {
    "defense": "Defense",
    "applicant": "Applicant",
    "insurance": "Insurance",
    "copy_service": "Copy service",
}

# How long a staged file waits for its record to be put together before ``sweep`` deletes it.
STAGED_HOURS = 6

# A name part keeps letters, digits, apostrophes and hyphens; anything else separates words, which
# the file name joins with "_" as the office does.
_NAME_WORD = re.compile(r"[A-Za-z0-9'-]+")

# `secrets.token_urlsafe(24)` is always 32 characters from this alphabet. Anything else is refused
# before it goes near a path.
_TOKEN = re.compile(r"[A-Za-z0-9_-]{32}")

# Fewer characters than this in the PDF's own text on page 1 means a scan, read by OCR instead.
_ENOUGH_TEXT = 40

# The first-page signs of each kind. Lower-case text; checked in `guess_kind`'s order.
_PROOF_OF_SERVICE = re.compile(
    r"proof of (electronic )?service|declaration of service|certificate of service"
)
_EMAIL_HEADER = re.compile(r"(?m)^\W{0,3}(from|sent|to|subject|cc|date)\s*:")
_MEDICAL_INDEX = re.compile(
    r"previously sent|attention\s*:?\s*medical providers|index of (the )?(medical )?records"
    r"|records? index|medical index"
)
_DECLARATION = re.compile(
    r"declaration|affidavit|attest|custodian of records|certification of records"
)
_DECLARATION_BODY = re.compile(
    r"custodian|penalty of perjury|true (and correct )?cop|4062\.3|records"
)
_LETTER = re.compile(
    r"dear (dr|doctor)\b|\badvocacy\b|\bre\s*:.{0,400}?\b(qme|ame|evaluat|examination)", re.S
)
_ENVELOPE = re.compile(
    r"\b(usps|postage|priority mail|first[- ]class|presorted|return service requested"
    r"|certified mail)\b"
)
# The office's main declaration is a few pages; a long file that opens with a custodian's
# declaration is a copy service's records, whose declarations the office ignores (2026-11-19).
_DECLARATION_MAX_PAGES = 5
_ENVELOPE_MAX_PAGES = 2

# Scanned images a record may arrive as, by their first bytes: JPEG, PNG, TIFF (both byte
# orders), GIF, BMP. Word and Outlook files are not among them: they need printing to PDF.
_IMAGE_SIGNATURES = (
    b"\xff\xd8\xff",
    b"\x89PNG\r\n\x1a\n",
    b"II*\x00",
    b"MM\x00*",
    b"GIF87a",
    b"GIF89a",
    b"BM",
)

# The first-page preview's size in pixels: wide enough to read a heading, small to send.
_PREVIEW_WIDTH = 600
_PREVIEW_MAX_HEIGHT = 1000


class UnreadableFile(Exception):
    """One of the files is not a PDF with pages. ``position`` is its place in the upload, from 1."""

    def __init__(self, position: int = 1):
        super().__init__(position)
        self.position = position


class ProtectedFile(UnreadableFile):
    """A PDF that cannot be opened without its password."""


@dataclass(frozen=True)
class Part:
    """One file of a combined record: what it is, the pages it fills (from 1, inclusive) and, from
    2026-11-26 on, the file's fingerprint (``sha256``), so a later upload of the same file is
    recognised (``api/ownership.uploaded_anywhere``) even though the record's own file is new."""

    kind: str
    start: int
    end: int
    sha256: str = ""

    def as_dict(self) -> dict:
        part: dict = {"kind": self.kind, "start": self.start, "end": self.end}
        if self.sha256:
            part["sha256"] = self.sha256
        return part


def _name_part(value: str) -> str:
    return "_".join(_NAME_WORD.findall(value))


def record_filename(last_name: str, first_name: str, patient_id: str, received: date) -> str:
    """``Last_First-ID-MMDDYYYY.pdf``, the office's own way of naming a record's file.

    A name of several words keeps every word (``De_La_Cruz_Maria-...``); a character a file name
    cannot carry separates words instead."""
    name = "_".join(p for p in (_name_part(last_name), _name_part(first_name)) if p)
    return f"{name}-{patient_id}-{received:%m%d%Y}.pdf"


# --- staging --------------------------------------------------------------------------------------


def staging_folder(upload_folder: str, user_id: int) -> Path:
    return Path(upload_folder) / str(user_id) / "staged"


def new_staged_path(upload_folder: str, user_id: int) -> tuple[str, Path]:
    """A new random token, and where ``user_id``'s file for it goes (the folder is created)."""
    token = secrets.token_urlsafe(24)
    folder = staging_folder(upload_folder, user_id)
    folder.mkdir(parents=True, exist_ok=True)
    return token, folder / f"{token}.pdf"


def staged_path(upload_folder: str, user_id: int, token: str) -> Path | None:
    """``user_id``'s staged file named by ``token``, or None when there is no such file.

    The file is FOUND by listing the caller's own staging folder, never built from the token, so
    no token - whatever it holds - can reach outside that folder or into another account's."""
    if not _TOKEN.fullmatch(token or ""):
        return None
    name = f"{token}.pdf"
    try:
        entries = list(staging_folder(upload_folder, user_id).iterdir())
    except OSError:  # no folder yet: nothing was ever staged here
        return None
    return next((entry for entry in entries if entry.name == name), None)


def sweep(upload_folder: str, now: float | None = None) -> int:
    """Delete every account's staged files older than ``STAGED_HOURS``; return how many went.

    A file that cannot be deleted is left for the next sweep."""
    cutoff = (time.time() if now is None else now) - STAGED_HOURS * 3600
    removed = 0
    for path in Path(upload_folder).glob("*/staged/*"):
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
                removed += 1
        except OSError:
            continue
    return removed


def remove_staged(path: Path) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


# --- reading a file -------------------------------------------------------------------------------


def page_count(path: str | Path) -> int:
    """How many pages the PDF at ``path`` has. Raises ``ProtectedFile`` for a PDF that needs a
    password to open, and ``UnreadableFile`` for anything else that is not a PDF with pages."""
    # A PDF says so in its first kilobyte. Checked first so that a file of another kind is refused
    # without being handed to PyMuPDF at all.
    if b"%PDF-" not in _head(path):
        raise UnreadableFile()
    try:
        with pymupdf.open(path, filetype="pdf") as doc:
            if doc.needs_pass:
                raise ProtectedFile()
            count = doc.page_count
    except UnreadableFile:
        raise
    except Exception:
        # PyMuPDF raises several types for an empty or damaged file.
        raise UnreadableFile() from None
    if count <= 0:
        raise UnreadableFile()
    return count


def _head(path: str | Path) -> bytes:
    try:
        with open(path, "rb") as handle:
            return handle.read(1024)
    except OSError:
        raise UnreadableFile() from None


def _is_image(head: bytes) -> bool:
    return head.startswith(_IMAGE_SIGNATURES)


def is_image(path: str | Path) -> bool:
    """Whether the received file is a scanned image, which ``make_pdf`` turns into a new PDF
    (a PDF is kept as it is). ``UnreadableFile`` when it cannot be read at all."""
    return _is_image(_head(path))


def make_pdf(source: Path, target: Path) -> int:
    """Put the received file ``source`` at ``target`` as a PDF and return its page count.

    A PDF is moved as it is. A scanned image - JPEG, PNG, TIFF (every page of a multi-page one),
    GIF or BMP - becomes a PDF of its pages, as Acrobat's Combine would have taken it. Anything
    else raises ``UnreadableFile`` (``ProtectedFile`` for a PDF that needs a password), and
    leaves nothing at ``target``."""
    head = _head(source)
    if _is_image(head):
        try:
            with pymupdf.open(stream=source.read_bytes()) as image:
                target.write_bytes(image.convert_to_pdf())
        except Exception:
            remove_staged(target)
            raise UnreadableFile() from None
    elif b"%PDF-" in head:
        os.replace(source, target)
    else:
        raise UnreadableFile()
    try:
        return page_count(target)
    except UnreadableFile:
        remove_staged(target)
        raise


def sha256_of(path: str | Path) -> str:
    """The file's SHA-256, read a megabyte at a time."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def first_page_png(path: str | Path) -> bytes:
    """A small picture of the first page, for the uploader to check what the file is. Its width
    is ``_PREVIEW_WIDTH`` pixels and its height at most ``_PREVIEW_MAX_HEIGHT``, whatever size the
    page declares (some scans declare pages of 150 inches)."""
    return page_png(path, 1)


def page_png(path: str | Path, number: int) -> bytes:
    """``first_page_png`` for page ``number`` (from 1): the first page of one of the files a
    record was put together from, inside the record's own PDF. ``UnreadableFile`` for a page the
    file does not have."""
    if number < 1:
        raise UnreadableFile()  # page 0 would read the LAST page: a list counts from its end too
    try:
        with pymupdf.open(path, filetype="pdf") as doc:
            page = doc[number - 1]
            width = max(page.rect.width, 1.0)
            height = max(page.rect.height, 1.0)
            zoom = min(_PREVIEW_WIDTH / width, _PREVIEW_MAX_HEIGHT / height)
            return page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False).tobytes("png")
    except Exception:
        raise UnreadableFile() from None


def first_page_text(path: str | Path) -> str:
    """The first page's text: what the PDF itself carries, or one OCR pass of the page for a scan.

    Best effort: an OCR failure (or no Tesseract) gives whatever text the PDF had, maybe none - the
    kind falls back to the file's name in the web app, and the uploader can change it."""
    text = ""
    try:
        with pymupdf.open(path, filetype="pdf") as doc:
            if doc.page_count:
                text = str(doc[0].get_text("text"))
    except Exception:
        return ""
    if len(text.strip()) >= _ENOUGH_TEXT:
        return text
    try:
        return extract_text_from_selected_pages(str(path), [1]) or text
    except Exception:
        return text


def _is_email(low: str) -> bool:
    headers = {match.group(1) for match in _EMAIL_HEADER.finditer(low[:2000])}
    return "from" in headers and bool({"subject", "sent"} & headers) and len(headers) >= 3


def guess_kind(text: str, pages: int) -> str:
    """What kind of file a first page of ``text`` opens (one of ``KINDS``); ``records`` when nothing
    says otherwise - most files are records. A guess: the uploader can change it."""
    low = text.lower()
    if _PROOF_OF_SERVICE.search(low):
        return "proof_of_service"
    if _is_email(low):
        return "email"
    if _MEDICAL_INDEX.search(low[:1500]):
        return "medical_index"
    if (
        pages <= _DECLARATION_MAX_PAGES
        and _DECLARATION.search(low)
        and _DECLARATION_BODY.search(low)
    ):
        return "declaration"
    if _LETTER.search(low[:3000]):
        return "advocacy_letter"
    if pages <= _ENVELOPE_MAX_PAGES and _ENVELOPE.search(low):
        return "envelope"
    return "records"


# --- what a file is: the model reads its first page -----------------------------------------

# Keyword rules alone were measured on the live box (2026-11-19, 16,429 first pages of 721
# finished records): they recognised the case's own declaration, letter and email only 63-84% of
# the time, and called 28% of the paperwork INSIDE copy-service records (subpoenas, their proofs
# of service, clinics' custodian declarations) one of the case's own papers. What tells those apart
# is what a page is FOR, which a model reads and a keyword does not. So the model decides, and the
# rules (`guess_kind`) stand in only when the model gives no answer - flagged for the uploader.
_KIND_SYSTEM = (
    "You sort the files a California workers' compensation case arrives in before a medical-legal "
    "evaluation (QME, AME or PQME). You are given how many pages one file has and the text of its "
    "FIRST page. A file can hold several documents: answer for the document its first page begins. "
    "The case's own papers are short - usually 1 to 5 pages each. A file of many pages that opens "
    "with a subpoena, a proof of service or a custodian's declaration is a copy service's packet "
    "of medical records: records. The kinds:\n"
    "advocacy_letter - a letter from an attorney, a claims office or a copy service TO the "
    "evaluating physician about this evaluation: it introduces the case, may ask the evaluator "
    "questions, and often lists or encloses the records - a letter that lists records is still "
    "advocacy_letter. Not a medical report (an earlier QME or AME report is records) and not a "
    "letter that is part of the medical records, such as a request to a clinic for its records.\n"
    "declaration - the declaration by the party sending this package (an attorney, a claims office "
    "or a copy service) that the records were served on the evaluator, often citing Labor Code "
    "4062.3 and often listing what was sent. Not a hospital's or clinic's custodian-of-records "
    "declaration about that facility's own records, and nothing that belongs to a subpoena: those "
    "are records.\n"
    "medical_index - a page that is mainly a list or index of the records in this package "
    "(facilities, dates, page counts) and is not itself a letter, an email or a declaration.\n"
    "proof_of_service - the proof that THIS package (the letter, the declaration or the records) "
    "was served on the evaluator or the parties of the case. Not the proof of service of a "
    "subpoena or of a deposition notice: that is records.\n"
    "email - a printout of an email (From, Sent, To, Subject) about this case - scheduling it or "
    "receiving its records - even when it lists the records. An email printed inside a clinic's "
    "chart is records.\n"
    "envelope - a mailing envelope, label or shipping slip.\n"
    "records - everything else: medical records and reports, depositions and transcripts, "
    "subpoenas and their papers, custodian declarations, bills, claim forms. "
    "When in doubt, records."
)
_KIND_SCHEMA = {
    "type": "object",
    "properties": {
        "kind": {"type": "string", "enum": list(KINDS)},
        "certain": {
            "type": "boolean",
            "description": "false when the page could also be another of the kinds",
        },
    },
    "required": ["kind", "certain"],
}
# A first page rarely holds more; a page of OCR noise is cut here rather than sent whole.
_KIND_TEXT_CHARS = 6000
# The longest a file waits for the model to say what it is. A first page is read in a second or
# two, but a model server that is slow or out of reach would hold the file at "Reading" while the
# call retries (a Gemini call may retry for minutes, a vLLM read waits up to ten) - and the record
# cannot be put together until every file is read. Past this the keyword rules guess and the file
# is flagged; the uploader confirms every file anyway.
KIND_WAIT_SECONDS = 15.0
# At most this many such calls at once. A call still running past the wait keeps its place until it
# ends, so with every place taken - the model server stalled - a file goes to the rules at once
# instead of waiting its full time too.
_KIND_CALLS = 4
_kind_places = threading.BoundedSemaphore(_KIND_CALLS)
_kind_pool = ThreadPoolExecutor(max_workers=_KIND_CALLS, thread_name_prefix="received-kind")


@dataclass(frozen=True)
class KindReading:
    """What a file is, and whether the uploader should look: ``check`` is set when the model was
    not certain or gave no answer (then ``source`` is ``rules`` - or ``none`` for a page with no
    text - and the keyword rules guessed)."""

    kind: str
    check: bool
    source: str


def read_kind(page_text: str, pages: int, *, wait: float = KIND_WAIT_SECONDS) -> KindReading:
    """What kind of file a first page of ``page_text`` opens, read by the ``extract`` stage's model.

    The same seam, routing and model as the header read (``services/extraction.py``), which reads
    these same front pages. Never raises, and never waits longer than ``wait`` seconds: with no
    text, or no usable answer in time (the model server off, slow or busy, a refusal, a reply
    outside the kinds), the keyword rules guess and the file is flagged."""
    if not page_text.strip():
        return KindReading("records", True, "none")
    answer = _model_kind(page_text, pages, wait)
    kind = answer.get("kind")
    if kind in KINDS:
        return KindReading(kind, answer.get("certain") is not True, "model")
    return KindReading(guess_kind(page_text, pages), True, "rules")


def _model_kind(page_text: str, pages: int, wait: float) -> dict:
    """The model's answer as a dict, or an empty one when there is none within ``wait`` seconds.
    The call runs on its own thread, so a slow one is left to finish there while the file moves
    on; it keeps its place among ``_KIND_CALLS`` until it ends."""
    if not _kind_places.acquire(blocking=False):
        logger.warning("received file: every kind call is still running; the rules guess")
        return {}
    try:
        future = _kind_pool.submit(_ask_model, page_text, pages)
    except RuntimeError:
        _kind_places.release()
        return {}
    future.add_done_callback(lambda _done: _kind_places.release())
    try:
        return future.result(timeout=wait)
    except TimeoutError:
        logger.warning("received file: the model gave no kind within %s s", wait)
    except Exception as exc:  # noqa: BLE001 - any failure leaves the rules and a flag
        logger.warning("received file: the model gave no kind (%s)", type(exc).__name__)
    return {}


def _ask_model(page_text: str, pages: int) -> dict:
    # BOTH halves resolve through `extract`, as in extraction.py: a bare get_provider() would take
    # the transport from the summarize stage while the model came from this one.
    response = provider_for_stage("extract").generate_structured(
        model=get_settings().model_for_stage("extract"),
        system=_KIND_SYSTEM,
        parts=[
            TextPart(
                f"This file has {pages} page(s). Its first page reads:\n\n"
                + page_text[:_KIND_TEXT_CHARS]
            )
        ],
        schema=_KIND_SCHEMA,
        temperature=0.0,
        stage="extract",
    )
    answer = json.loads(response.text or "{}")
    return answer if isinstance(answer, dict) else {}


# --- joining --------------------------------------------------------------------------------------


def combine(sources: list[tuple[str | Path, str]], out_path: str) -> list[Part]:
    """Join ``[(pdf_path, kind)]`` into one PDF at ``out_path``, in the order given.

    Returns each file's place in the joined PDF. Raises ``UnreadableFile`` - writing nothing - for
    the first file that is not a readable PDF with at least one page: a record silently missing one
    of the files it arrived in is worse than an upload refused (the old split upload skipped
    them). PyMuPDF copies the pages as they are; measured on 2,000 scan-sized pages it needs about
    the joined file's size in memory, half what pypdf needed.

    ONE file is not joined to anything: it is copied to ``out_path`` as it is - byte for byte the
    file received, with none of the joining's memory - once its pages are counted."""
    if len(sources) == 1:
        return [_copy_alone(*sources[0], out_path)]
    out = pymupdf.open()
    parts: list[Part] = []
    page = 1
    try:
        for position, (path, kind) in enumerate(sources, start=1):
            try:
                with pymupdf.open(path, filetype="pdf") as source:
                    count = source.page_count
                    if count > 0:
                        insert_pages(out, source)
            except Exception:
                raise UnreadableFile(position) from None
            if count <= 0:
                raise UnreadableFile(position)
            parts.append(Part(kind, page, page + count - 1))
            page += count
        out.save(out_path)
    finally:
        out.close()
    return parts


def _copy_alone(path: str | Path, kind: str, out_path: str) -> Part:
    """A record that came as one file: the file itself, copied to ``out_path``."""
    count = page_count(path)  # ``UnreadableFile`` (position 1) before anything is written
    shutil.copyfile(path, out_path)
    return Part(kind, 1, count)
