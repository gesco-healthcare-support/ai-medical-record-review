"""Changing what was given when a record was uploaded (the office's ask, 2026-11-30).

An uploader who picked the wrong type of visit (a late-meds record entered as a regular visit, with
an old appointment date, came up yellow and was listed by the wrong deadline), mistyped the
patient's name, or put the files in the wrong order should not have to delete the record and upload
it again. "Edit upload" opens the upload form filled in as it was, and saving it changes the record.

Changing the typed fields is instant: they are columns of the record. Changing its FILES - their
order, their kinds, adding a forgotten file or removing a wrong one - rebuilds the record's PDF
(``rebuild``) FROM THE RECORD'S OWN FILE: each of the files it was put together from is a page
range of it (``documents.received_parts``), so nothing the uploader sent the first time is needed
again. The pages already read move with their file (``move_page_texts``), so nothing is read twice;
only the pages of a file added now are read, by the usual reading queued at upload.

The files can change only until identification has produced anything (``files_locked``; the
office's answer, 2026-11-30): every row and summary is tied to page numbers, and moving a file moves
the pages under them. After that every typed field can still be changed.

Nothing here logs a file name, a patient field or page text: they are patient data.
"""

import logging
from dataclasses import dataclass
from pathlib import Path

import pymupdf
from sqlalchemy import delete, exists, select, update
from sqlalchemy.orm import Session

from app.models import Document, Job, PageText, ReviewRow, SegmentRow, Summary
from app.services import received_files
from app.services.jobs import ACTIVE_STATES
from app.services.pdf_join import insert_pages
from app.services.received_files import Part, UnreadableFile

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Source:
    """One file of the record as the edit lists it, in its new place: one of the files the record
    was put together from (``part``, its index in ``current_parts``), or a file the editor staged
    now (``path``, with its fingerprint)."""

    kind: str
    part: int | None = None
    path: Path | None = None
    sha256: str = ""


# A run of the record's pages kept by the edit: its first and last page before, and its first page
# after. Ranges rather than a page-by-page map: a record holds thousands of pages.
Move = tuple[int, int, int]


def current_parts(document: Document) -> list[Part]:
    """The files the record was put together from, in their order. A record stored without that
    list counts as one file, the medical records."""
    stored = document.received_parts or []
    if not stored:
        return [Part("records", 1, document.page_count)]
    return [
        Part(str(p["kind"]), int(p["start"]), int(p["end"]), str(p.get("sha256") or ""))
        for p in stored
    ]


def files_locked(session: Session, document_id: str) -> bool:
    """Whether the record's files can no longer change: a job is under way on it, or
    identification has left anything tied to its page numbers - the machine's rows of any run, the
    reviewer's rows or summaries. A run stopped or failed before it produced a row locks nothing.

    Read with queries, never the loaded relationships, so a caller holding the record's row lock
    sees what is committed now."""
    active = exists().where(Job.document_id == document_id, Job.state.in_(ACTIVE_STATES))
    machine = exists().where(SegmentRow.job_id == Job.id, Job.document_id == document_id)
    reviewer = exists().where(ReviewRow.document_id == document_id)
    summaries = exists().where(Summary.document_id == document_id)
    return bool(session.scalar(select(active | machine | reviewer | summaries)))


def same_files(current: list[Part], sources: list[Source]) -> bool:
    """Every one of the record's files, in the same order, and none added: the pages stay where
    they are. The kinds may still differ."""
    return all(source.path is None for source in sources) and [
        source.part for source in sources
    ] == list(range(len(current)))


def same_kinds(current: list[Part], sources: list[Source]) -> bool:
    """``same_files``, and each with the kind it had."""
    return same_files(current, sources) and all(
        source.kind == part.kind for source, part in zip(sources, current, strict=True)
    )


def relabelled(current: list[Part], sources: list[Source]) -> list[Part]:
    """The record's files where they are, with the kinds the edit gives them."""
    return [
        Part(source.kind, part.start, part.end, part.sha256)
        for source, part in zip(sources, current, strict=True)
    ]


def rebuild(
    stored_path: str, current: list[Part], sources: list[Source], out_path: str
) -> tuple[list[Part], list[Move]]:
    """Write the record's PDF anew at ``out_path``, its files in the order ``sources`` gives:
    each of the record's own files copied from its pages of ``stored_path``, each staged file
    whole. Returns the new list of files and where the record's kept pages went.

    A record left with ONE file that was staged now is that file as it is, byte for byte, as an
    upload of one file is (``received_files.combine``). A staged file that is not a readable PDF
    raises ``UnreadableFile`` with its place in the list; nothing is left at ``out_path``."""
    if len(sources) == 1 and sources[0].path is not None:
        only = sources[0]
        part = received_files.combine([(str(only.path), only.kind)], out_path)[0]
        return [Part(part.kind, part.start, part.end, only.sha256)], []
    out = pymupdf.open()
    parts: list[Part] = []
    moves: list[Move] = []
    page = 1
    try:
        with pymupdf.open(stored_path, filetype="pdf") as record:
            for position, source in enumerate(sources, start=1):
                if source.part is not None:
                    old = current[source.part]
                    insert_pages(out, record, from_page=old.start - 1, to_page=old.end - 1)
                    count = old.end - old.start + 1
                    moves.append((old.start, old.end, page))
                    sha256 = old.sha256
                else:
                    count = _insert_staged(out, source.path, position)
                    sha256 = source.sha256
                parts.append(Part(source.kind, page, page + count - 1, sha256))
                page += count
        out.save(out_path)
    except BaseException:
        received_files.remove_staged(Path(out_path))
        raise
    finally:
        out.close()
    return parts, moves


def _insert_staged(out: pymupdf.Document, path: Path | None, position: int) -> int:
    """Append the staged file at ``path`` to ``out``; its page count. ``UnreadableFile`` with
    ``position`` for a file that is not a PDF with pages."""
    try:
        with pymupdf.open(path, filetype="pdf") as staged:
            count = staged.page_count
            if count > 0:
                insert_pages(out, staged)
    except Exception:
        raise UnreadableFile(position) from None
    if count <= 0:
        raise UnreadableFile(position)
    return count


def move_page_texts(session: Session, document_id: str, moves: list[Move]) -> None:
    """Carry the pages already read to their new places, and drop the text of every page no longer
    in the record (a file removed). Part of the caller's transaction; nothing is committed.

    The (document, page) key is unique at every row, so the pages kept first go to negative numbers
    - no page has one -, then whatever is left at a positive number is a page removed, and then the
    numbers turn back."""
    for old_start, old_end, new_start in moves:
        session.execute(
            update(PageText)
            .where(PageText.document_id == document_id, PageText.page.between(old_start, old_end))
            .values(page=-(PageText.page - old_start + new_start))
            .execution_options(synchronize_session=False)
        )
    session.execute(
        delete(PageText)
        .where(PageText.document_id == document_id, PageText.page > 0)
        .execution_options(synchronize_session=False)
    )
    session.execute(
        update(PageText)
        .where(PageText.document_id == document_id, PageText.page < 0)
        .values(page=-PageText.page)
        .execution_options(synchronize_session=False)
    )


def remove_file(path: str) -> None:
    """Delete a record's previous file once the new one is stored. Best effort: a file left
    behind is disk space, not a wrong record."""
    try:
        Path(path).unlink()
    except OSError as exc:
        logger.warning("could not delete a record's previous file: %s", type(exc).__name__)
