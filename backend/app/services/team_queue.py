"""Records nobody has started, put into the team queue (the office's answer, 2026-11-30).

Since 2026-11-25 a record uploaded with "Upload records" goes into the TEAM QUEUE: it belongs to
nobody until a reviewer starts Identify on it, and every reviewer sees the queue, closest deadline
first (`Document.team_queue_since`, `GET /api/documents/queue`). Records uploaded before that stayed
in their uploader's own list, where - now that lists sort by deadline - new work is hard to tell
from work under way. So the ones nobody has started go into the queue too, once, by an admin's
command (`python -m app.cli queue unstarted`).

A record is moved only when nobody has started it and nobody chose its account for it
(`_never_started`): it is outside the queue, still `uploaded`, Identify never ran on it (no segment
or classify job, whatever became of it), it has no rows, it is not marked Completed, and no admin
uploaded it for that account or assigned it there - an admin's choice of reviewer stands, as it does
for a new upload. Its place in the queue is its upload time.

Nothing here logs a file name or a patient field: ids and counts only.
"""

from collections.abc import Collection, Iterable

from sqlalchemy import ColumnElement, CursorResult, and_, exists, or_, select, update
from sqlalchemy.orm import Session

from app.models import AuditLog, Document, Job, ReviewRow, User
from app.services.audit import audit

# The jobs that identify a record: Identify itself, and the classify job the old split upload ran.
IDENTIFY_KINDS = ("segment", "classify")
# The audit rows an upload writes; with "for user <id>" in the detail, an admin chose the account.
UPLOAD_ACTIONS = ("upload", "combine_upload", "aggregate_upload")
# The audit row each record moved gets, under the admin who ran the command.
PUT_ACTION = "team_queue.put"
PUT_DETAIL = "never identified"


def _never_started() -> ColumnElement[bool]:
    """A record nobody has started and nobody placed: what may go into the team queue."""
    identified = exists().where(Job.document_id == Document.id, Job.kind.in_(IDENTIFY_KINDS))
    has_rows = exists().where(ReviewRow.document_id == Document.id)
    placed = exists().where(
        AuditLog.document_id == Document.id,
        or_(
            AuditLog.action == "assign",
            and_(AuditLog.action.in_(UPLOAD_ACTIONS), AuditLog.detail.like("%for user %")),
        ),
    )
    return and_(
        Document.team_queue_since.is_(None),
        Document.status == "uploaded",
        Document.completed_at.is_(None),
        ~identified,
        ~has_rows,
        ~placed,
    )


def never_started(session: Session, owners: Collection[int] = ()) -> list[Document]:
    """The records that may go into the team queue, oldest upload first; only `owners`' when
    given."""
    query = select(Document).where(_never_started())
    if owners:
        query = query.where(Document.user_id.in_(owners))
    return list(session.scalars(query.order_by(Document.created_at)).all())


def join_queue(session: Session, document: Document) -> bool:
    """Put one record into the team queue, at its upload time, if nobody has started it and nobody
    chose its account for it (`_never_started`) - the record an uploader marked for an outside
    vendor and then marked in house again. Nothing is committed here. Returns whether it went."""
    changed = session.execute(
        update(Document)
        .where(Document.id == document.id, _never_started())
        .values(team_queue_since=Document.created_at)
        .execution_options(synchronize_session=False)
    )
    went = isinstance(changed, CursorResult) and changed.rowcount == 1
    if went:
        session.refresh(document, ["team_queue_since"])
    return went


def put_in_queue(session: Session, documents: Iterable[Document], by: User) -> int:
    """Put each record into the team queue, at its upload time; return how many went.

    Each is checked again as it is moved, so a record a reviewer started (or an admin assigned)
    since it was listed stays where it is. Every record moved gets an audit row under `by`, the
    admin who ran the command, committed with the move."""
    moved = 0
    for document_id in [document.id for document in documents]:
        changed = session.execute(
            update(Document)
            .where(Document.id == document_id, _never_started())
            .values(team_queue_since=Document.created_at)
            .execution_options(synchronize_session=False)
        )
        if isinstance(changed, CursorResult) and changed.rowcount == 1:
            audit(session, PUT_ACTION, by.id, document_id, detail=PUT_DETAIL)
            moved += 1
        else:
            session.rollback()
    session.expire_all()
    return moved
