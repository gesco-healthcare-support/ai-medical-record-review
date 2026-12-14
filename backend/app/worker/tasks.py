"""RQ worker task functions (torch-heavy; imported only in worker processes).

Each opens its OWN Session (never shared across processes/threads), loads the Job + Document, runs
the pipeline, and drives the state machine (queued -> running -> done/error) + throttled DB
progress. A PipelineError -> job.state=error + a friendly user_message (technical detail logged
server-side, ids only). The worker is the single writer of Document.status after enqueue.
"""

import logging
import re
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, select, update

from app.config import get_settings
from app.db import get_engine, get_sessionmaker
from app.errors import OcrUnavailableError, user_facing_message
from app.models import (
    Document,
    Job,
    PageText,
    ReplacedReviewRow,
    ReviewRow,
    SegmentRow,
    Summary,
)
from app.services import catalog
from app.services.audit import audit
from app.services.jobs import (
    INTERRUPTIBLE_DOCUMENT_STATUSES,
    STATUS_ON_CANCEL,
    STATUS_ON_DONE,
    mark_terminal,
)
from app.services.pools import PoolTimeout, drain_pool
from app.worker.cancel import (
    clear_cancel,
    clear_current_job,
    current_job_cancelled,
    set_current_job,
)
from app.worker.failures import (
    JobCancelled,
    JobNeedsAttention,
    JobPaused,
    classify_failure,
    reason_for,
)
from app.worker.finalizers import on_job_failed, on_job_stopped
from app.worker.queues import enqueue_upload_ocr, get_redis, queue_for, worker_fn

logger = logging.getLogger(__name__)

_PROGRESS_MIN_INTERVAL = 1.0  # seconds between same-stage progress writes (DB contention guard)


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _replaced_rows_detail(lost: dict[str, int], *, had_baseline: bool) -> str:
    """Non-PHI audit detail for a row-set replacement: counts only, in the shape `_rows_edit_detail`
    already established for the reviewer-side edit.

    Without an earlier generation to compare against, the two correction counts would both read 0 -
    which is indistinguishable from a document nobody had corrected. So say `baseline none` instead
    of printing a zero that cannot be trusted. That distinction is the whole point of the record.
    """
    if not had_baseline:
        return f"rows {lost['rows']}->0 (baseline none)"
    return (
        f"rows {lost['rows']}->0 "
        f"(recategorized {lost['recategorized']}, respanned {lost['respanned']})"
    )


def _prior_model_rows(session, document_id: str, current_job_id: int):
    """`(start, end, category)` from the newest EARLIER segment generation of this document.

    A re-segmented document keeps every generation's `SegmentRow`s, so "the model's answer" has to
    be pinned to one job: the most recent segment job that is not the one now running and that
    actually produced rows. Empty when there is no earlier generation - which is the honest state
    for a document segmented once, and is why the audit detail distinguishes "no corrections" from
    "no baseline to compare against".
    """
    prior_job = session.scalars(
        select(Job.id)
        .join(SegmentRow, SegmentRow.job_id == Job.id)
        .where(Job.document_id == document_id, Job.kind == "segment", Job.id != current_job_id)
        .order_by(Job.id.desc())
        .limit(1)
    ).first()
    if prior_job is None:
        return []
    return session.execute(
        select(SegmentRow.start, SegmentRow.end, SegmentRow.category).where(
            SegmentRow.job_id == prior_job
        )
    ).all()


def _lost_corrections(review_rows, model_rows) -> dict[str, int]:
    """How much reviewer work a row-set replacement is about to destroy, as counts.

    `review_rows` is the editable set about to be deleted, `model_rows` the `SegmentRow` output of
    the run that produced it - both as `(start, end, category)` triples. Comparing the two on an
    IDENTICAL page span is the only way to tell a reviewer's decision from the model's: `ReviewRow`
    starts as a copy of `SegmentRow`, so a difference is a human acting (the same method used to
    audit the shipped categorization rules, which found 97 corrections across 4,040 rows).

    Three counts, because they are three different losses:

        rows            how many editable rows are going away, correction or not
        recategorized   same span, different category - a category the reviewer chose
        respanned       a span the model never proposed - a split or merge the reviewer made

    `respanned` is deliberately separate rather than folded in: a moved boundary is not a category
    correction, and it is the class that #136 showed can decide a whole document. Note it also
    counts a row the model produced in a DIFFERENT generation, so on a document re-segmented more
    than once it is an upper bound.

    `include` is NOT compared, because `SegmentRow` has no such column - a reviewer's tick is
    invisible to this and is not claimed to be counted. Counts only, never a title: titles carry
    physician names and must not reach the audit table.
    """
    review = list(review_rows)
    by_span = {(int(s), int(e)): str(c) for s, e, c in model_rows}
    counts = {"rows": len(review), "recategorized": 0, "respanned": 0}
    for start, end, category in review:
        was = by_span.get((int(start), int(end)))
        if was is None:
            counts["respanned"] += 1
        elif was != str(category):
            counts["recategorized"] += 1
    return counts


def _run(job_id, work) -> None:
    """Shared runner: mark running, provide a throttled report(), run work(session, job, report),
    finalize done/error. work() persists its own rows/summaries on the given session."""
    # Give this work-horse its OWN connection pool before touching the database. This is the single
    # entry point for every job kind, and a horse is a fork of the worker parent, which has already
    # opened a pooled connection (`__main__._user_ids` enumerates queue lanes before `work()`). The
    # fork inherits that socket, so without this call parent and child SHARE one connection: the
    # horse opens a transaction on it and Force stop then SIGKILLs the horse mid-transaction, leaving
    # the socket INTRANS. The parent's next checkout - which is exactly where the stopped callback in
    # finalizers.py runs - dies with "can't change 'autocommit' now". pool_pre_ping does not save it,
    # because psycopg raises ProgrammingError rather than a disconnect error, so the pool propagates
    # it instead of reconnecting. That silently defeated force-stop finalization until this landed.
    #
    # dispose(close=False) is SQLAlchemy's documented fork initializer: it de-references the inherited
    # pool WITHOUT closing the parent's sockets (close=False exists for precisely this, per the 1.4.33
    # changelog), so the horse builds its own connections and can never corrupt one the parent reuses.
    get_engine().dispose(close=False)
    with get_sessionmaker()() as session:
        job = _take(session, job_id)
        if job is None:
            return
        # Publish which job this forked work-horse owns, so generate_with_retry's backoff can check
        # for a cancel without a session or a job argument. Cleared in the finally below.
        set_current_job(job_id)

        last_write = 0.0

        def report(stage, current, total):
            nonlocal last_write
            # BEFORE the throttle, deliberately: a job that reports faster than once a second - the
            # normal case for summarize and classify - would otherwise swallow the stop indefinitely.
            if current_job_cancelled():
                raise JobCancelled(current, total)
            now = time.monotonic()
            # Stage changes always write (the UI keys its label off them); same-stage ticks
            # are rate-limited so per-row progress does not contend with the job's own inserts.
            #
            # `current < total` exempts the write that COMPLETES a stage, and it is not cosmetic.
            # Every stage ends `report(stage, i, total)` for the last item and then
            # `report(stage, total, total)`, back to back - so the completion write always lands
            # inside the interval and was always dropped. Nothing writes it afterwards either: the
            # success path in `_run` sets `state = "done"` without touching `current`, unlike
            # `mark_terminal`, which takes an explicit `done=` for cancel and needs_attention.
            #
            # The finished job then keeps a permanent record of having processed fewer items than it
            # had. Measured on the box 2026-08-28 over every completed job: dedup 30 of 57 (52.6%),
            # segment 7 of 68, gaps of 1 to 14. Summarize never shows it only because its rows are
            # slow enough that a second always passes. That number is read by the Duplicates tab
            # while a check runs, and by anyone reading job history afterwards - where "83/89 done"
            # says six sub-documents were skipped, which is a defect that did not happen.
            if stage == job.stage and current < total and now - last_write < _PROGRESS_MIN_INTERVAL:
                return
            if stage != job.stage:
                logger.info("job %s stage %r on document %s", job_id, stage, job.document_id)
            job.stage, job.current, job.total = stage, current, total
            session.commit()
            last_write = now

        try:
            try:
                work(session, job, report)
            except JobPaused as sig:
                # Resumable summarize: transient pressure -> keep the persisted rows + auto-resume.
                _finalize_paused(session, job_id, sig)
                return
            except JobCancelled as sig:
                # The reviewer asked to stop: a normal outcome, so no rollback and no error message.
                _finalize_cancelled(session, job_id, sig)
                return
            except JobNeedsAttention as sig:
                # Resumable summarize: a permanent failure -> calm terminal state, partial kept.
                _finalize_needs_attention(session, job_id, sig)
                return
            except Exception as exc:
                _finalize_failed(session, job_id, exc)
                # The return STAYS here. A helper cannot end this try block, and falling through
                # would mark a failed job done.
                return

            _finalize_done(session, job, job_id)
        finally:
            # A forked work-horse exits after one job, so this is belt-and-braces there - but it is
            # load-bearing for the tests, which run many jobs in one process, and for any future
            # non-forking worker where a stale id would cancel the NEXT job on this process.
            clear_current_job()


def _job_timeout(session, document_id) -> int:
    """Size-aware RQ wall-clock cap for a (re)enqueue (mirrors services.jobs.enqueue)."""
    settings = get_settings()
    pages = getattr(session.get(Document, document_id), "page_count", 0) or 0
    return settings.effective_job_timeout(pages)


def _finalize_failed(session, job_id, exc) -> None:
    """Terminal-error finalizer: roll back, record a friendly message, and move the document out of
    the stage THIS job put it in - and only that stage.

    The caller's ``return`` deliberately stays in the caller. A helper cannot end ``_run``'s try
    block, so moving that ``return`` in here would let ``_run`` fall through to the success path and
    mark a FAILED job done.
    """
    session.rollback()  # the work may have died mid-transaction
    job = session.get(Job, job_id)
    job.state = "error"
    job.error = user_facing_message(exc)  # friendly; never the raw vendor error
    job.finished_at = _utcnow()
    document = session.get(Document, job.document_id)
    # Only move the document out of the stage THIS job put it in. Every other terminal
    # writer already refuses to do more than that - mark_terminal's
    # document_status_only_when, the failure callback, orphan recovery - and this path
    # was the one that did not, so which failure mode killed a job decided whether the
    # record survived it. An advisory dedup raising mid-run used to flip a fully
    # summarized record to "Failed" on the landing page and offer to "start again",
    # which points at re-running identification and deletes review_rows.
    if document is not None and document.status in INTERRUPTIBLE_DOCUMENT_STATUSES:
        document.status = "error"
    session.commit()
    logger.exception("job %s (%s) failed on document %s", job_id, job.kind, job.document_id)


def _finalize_done(session, job, job_id) -> None:
    """Success finalizer: mark the job done and advance the document to this kind's done status."""
    job.state = "done"
    job.finished_at = _utcnow()
    document = session.get(Document, job.document_id)
    done_status = STATUS_ON_DONE[job.kind]
    if document is not None and done_status is not None:
        document.status = done_status
    session.commit()
    logger.info("job %s (%s) done on document %s", job_id, job.kind, job.document_id)


def _take(session, job_id):
    """The job this work-horse should run, marked running - or None when the row vanished or the
    job stepped aside for another reviewer (``_step_aside``) and is still queued for a later turn."""
    job = session.get(Job, job_id)
    if job is None:
        logger.warning("job %s vanished before it ran", job_id)
        return None
    if _step_aside(session, job):
        return None
    job.state = "running"
    job.started_at = _utcnow()
    session.commit()
    logger.info("job %s (%s) started on document %s", job_id, job.kind, job.document_id)
    return job


def _dispatch_again(
    session,
    job,
    *,
    delay: timedelta | None = None,
    at_front: bool = False,
    rq_id: str | None = None,
) -> None:
    """Put the SAME job back on its owner's lane as a fresh RQ job, and record that RQ id.

    The two callers are a paused summarize's delayed resume and an identify job stepping aside for
    another reviewer (``_step_aside``). One helper, because a re-dispatch that drops the finalizers
    leaves a force-stopped run wedged ``running`` - and a resumed summarize, the longest-running job
    in the system, is the likeliest to be force-stopped. The fresh RQ id is recorded so orphan
    recovery and Force stop correlate the new dispatch, not the run that just returned.
    """
    from rq import Callback

    # Same lane as the original dispatch: a re-dispatched job must not jump onto the shared base
    # queue, or it would start blocking other users.
    owner = getattr(session.get(Document, job.document_id), "user_id", None)
    queue = queue_for(job.kind, owner)
    kwargs = {
        "job_timeout": _job_timeout(session, job.document_id),
        "on_stopped": Callback(on_job_stopped),
        "on_failure": Callback(on_job_failed),
    }
    if rq_id is not None:
        kwargs["job_id"] = rq_id
    if delay is not None:
        rq_job = queue.enqueue_in(delay, worker_fn(job.kind), job.id, **kwargs)
    else:
        rq_job = queue.enqueue(worker_fn(job.kind), job.id, at_front=at_front, **kwargs)
    job.rq_job_id = rq_job.id


def _step_aside(session, job) -> bool:
    """True if this identify job went back to the front of its lane so a waiting reviewer goes
    first (app/worker/fairness.py). A job the reviewer asked to stop never steps aside: it runs, and
    its first progress report ends it."""
    from rq import get_current_job

    from app.worker import fairness

    if job.cancel_requested:
        return False
    owner = getattr(session.get(Document, job.document_id), "user_id", None)
    current = get_current_job()
    if not fairness.should_step_aside(
        job.kind,
        owner,
        get_settings().identify_per_reviewer_cap,
        get_redis(),
        current_rq_id=current.id if current else None,
    ):
        return False
    # The new RQ id is committed BEFORE the job goes back on the queue. Enqueue-then-commit would,
    # on a failed commit, leave a queued copy AND run this one now: the same job twice.
    previous = job.rq_job_id
    job.rq_job_id = f"{job.id}-turn-{uuid.uuid4().hex[:8]}"
    session.commit()
    try:
        _dispatch_again(session, job, at_front=True, rq_id=job.rq_job_id)
    except Exception:
        # Could not put it back (Redis gone between the check and here): run it now instead. The
        # cost is today's behaviour; the alternative is a job that never runs.
        job.rq_job_id = previous
        session.commit()
        logger.warning("job %s could not step aside; running it now", job.id, exc_info=True)
        return False
    logger.info(
        "job %s stepped aside: its reviewer is at the identify cap and another reviewer is waiting",
        job.id,
    )
    return True


def _finalize_paused(session, job_id, sig: JobPaused) -> None:
    """Persist progress + schedule a delayed resume of the SAME job. document.status stays
    in-flight ("summarizing") so the UI keeps showing progress ("paused, will retry"). A fresh RQ
    job id is recorded so orphan recovery correlates the scheduled resume, not the finished run."""
    job = session.get(Job, job_id)
    job.state = "paused"
    job.stage = "paused"
    job.current, job.total = sig.done, sig.total
    job.attempts = (job.attempts or 0) + 1
    try:
        _dispatch_again(session, job, delay=timedelta(seconds=sig.delay))
        session.commit()
    except Exception:
        # Could not schedule the resume (e.g. Redis down): fail visibly rather than strand paused.
        session.rollback()
        job = session.get(Job, job_id)
        job.state = "interrupted"
        job.finished_at = _utcnow()
        document = session.get(Document, job.document_id)
        if document is not None:
            document.status = "interrupted"
        session.commit()
        logger.warning(
            "resume enqueue failed for job %s; marked interrupted", job_id, exc_info=True
        )
        return
    logger.info(
        "job %s paused after %d/%d; resume scheduled in %ss (attempt %d)",
        job_id,
        sig.done,
        sig.total,
        sig.delay,
        job.attempts,
    )


def _finalize_cancelled(session, job_id, sig: JobCancelled) -> None:
    """Terminal state for a reviewer-requested stop. Mirrors _finalize_paused, minus the resume.

    Three deliberate choices:

    NO session.rollback(). Whatever the job committed is the reviewer's - a cancelled summarize's
    finished summaries, a cancelled classify's categorized rows - and hiding completed work would be
    the surprising outcome. `error` stays NULL: a stop is not a fault, and putting "cancelled" there
    would corrupt the failure metrics that `error` and `interrupted` exist to carry.

    A SCHEDULED resume is cancelled too. After a pause, `job.rq_job_id` points at the delayed RQ job,
    not the original run, so without this a cancelled summarize would quietly reappear minutes later.

    STATUS_ON_CANCEL, not STATUS_ON_DONE: a cancelled segment run has no rows, and "reviewing" would
    render an empty editor as though the record contained nothing.
    """
    job = session.get(Job, job_id)
    # Through mark_terminal, so a cooperative stop and a forced one write the SAME terminal state
    # via the same code path - see app/worker/finalizers.py.
    mark_terminal(
        session,
        job_id,
        "cancelled",
        stage="cancelled",
        done=sig.done,
        total=sig.total,
        document_status=STATUS_ON_CANCEL[job.kind],
    )

    if job.rq_job_id:
        try:
            from rq.job import Job as RQJob

            RQJob.fetch(job.rq_job_id, connection=get_redis()).cancel()
        except Exception:
            # Already gone, never scheduled, or Redis is down. The DB row is already terminal, which
            # is what the UI and the one-active-job index read, so this is not worth failing over.
            logger.info("no scheduled RQ job to cancel for job %s", job_id, exc_info=True)

    clear_cancel(job_id)
    logger.info("job %s (%s) cancelled at %d/%d", job_id, job.kind, sig.done, sig.total)


def _finalize_needs_attention(session, job_id, sig: JobNeedsAttention) -> None:
    """Terminal, calm outcome: some sub-documents could not be summarized. Successful summaries are
    already persisted (per-row); record the friendly reason + the affected rows (non-PHI)."""
    job = session.get(Job, job_id)
    job.state = "needs_attention"
    job.error = sig.message
    job.attention = {"rows": sig.rows, "message": sig.message}
    job.finished_at = _utcnow()
    document = session.get(Document, job.document_id)
    if document is not None:
        document.status = "needs_attention"
    session.commit()
    logger.info("job %s needs attention: %d row(s) could not be summarized", job_id, len(sig.rows))


def _is_retryable_notice(summary: Summary) -> bool:
    """A delivered "unintelligible" notice that should be RE-ATTEMPTED rather than reused.

    The needs_attention banner tells the reviewer to "review, correct, or exclude them, then
    summarize again". Without this, a notice row makes that instruction a no-op: the skip-done
    reconciliation reuses any Summary whose row identity still matches, so the row would never be
    re-read and a transient Tesseract timeout would become permanent by having been DELIVERED. That
    is the failure page_text.py guards against in four separate places ("a cached failure must not
    become permanent"); a notice is a cached failure with a friendlier face.

    Only NOTICE-ONLY rows qualify (`model IS NULL`). A row summarized off its readable pages holds
    real clinical content, and discarding that to re-OCR on every run would be a regression rather
    than a retry. A reviewer edit also wins: having corrected the entry by hand, they do not want it
    replaced by a fresh notice.
    """
    return (
        bool(summary.unreadable)
        and summary.model is None
        and summary.edited_text is None
        and summary.edited_title is None
        and summary.edited_date is None
    )


# Titles of a records-review block embedded in an evaluation. Matched ONLY against rows the reviewer
# left EXCLUDED, which is what keeps this away from the documents that share the wording and are
# genuinely delivered - "Medical Record Excerpt - MRI of Right Knee" reaches category 3 and IS
# summarized, and a title pattern alone cannot tell it from the block we want to announce.
_EMBEDDED_REVIEW_TITLE = re.compile(
    r"review of medical record|medical record.{0,3} excerpt|excerpted medical record"
    r"|medical records review",
    re.I,
)

# The evaluation categories an embedded review belongs to. A records review is a section INSIDE a
# medical-legal evaluation, so this is what distinguishes the case the reviewer described from a
# standalone subpoenaed excerpt sitting in a block of legal paperwork - measured on the box, the
# latter's nearest delivered neighbour is an unrelated office visit three rows back, and hanging a
# note about 30 pages off that summary would tell the reader something untrue about the visit.
_EMBEDDED_REVIEW_HOSTS = frozenset({"12", "13"})


def _seed_embedded_review_pages(session, document_id, rows) -> None:
    """Attach each excluded records-review block to the evaluation it sits inside, as row data.

    `summarize_engine` is deliberately DB-free and sees one row at a time, so it cannot look at a
    row's neighbours. This is the only layer that can, and it hands the answer down the same way
    `unreadable_pages` is handed down.

    Walks BACK from the excluded block past any other excluded rows - a review is routinely preceded
    by its own cover letter, also excluded - to the nearest row that is actually being summarized.
    Only an evaluation hosts a tag; anything else means this is not an embedded review and gets none.
    """
    ordered = session.scalars(
        select(ReviewRow).where(ReviewRow.document_id == document_id).order_by(ReviewRow.idx)
    ).all()
    by_span: dict[tuple[int, int], list[int]] = {}
    for position, review_row in enumerate(ordered):
        if review_row.include or not _EMBEDDED_REVIEW_TITLE.search(review_row.title or ""):
            continue
        host = next(
            (candidate for candidate in reversed(ordered[:position]) if candidate.include), None
        )
        if host is None or str(host.category) not in _EMBEDDED_REVIEW_HOSTS:
            continue
        key = (int(host.start), int(host.end))
        by_span.setdefault(key, []).extend(range(int(review_row.start), int(review_row.end) + 1))
    for row in rows:
        row["embedded_review_pages"] = by_span.get((int(row["start"]), int(row["end"])), [])


def _build_summary(job, idx, row, output, part=0) -> Summary:
    """One Summary ORM row from a summarize_row output + its source row (legacy shape).

    ``output`` is ONE visit's output and ``part`` its place among its row's visits - see
    `summarize_engine.visit_outputs`. A row that records a single visit is part 0, as every row was
    before a page could be split."""
    return Summary(
        document_id=job.document_id,
        job_id=job.id,
        idx=idx,
        part=part,
        title=output["summaryTitle"],
        date=output.get("summaryDate") or "-",
        text=output["summaryText"],
        source_text=output.get("sourceText"),
        verified=bool(output.get("verified")),
        verified_text=output.get("verifiedText"),
        verified_title=output.get("verifiedTitle"),
        verify_issues=output.get("verifyIssues"),
        # The row's own review flag, a body the model cut off at the token cap, OR a body answered by
        # the fallback model after the configured one was refused: all three mean a human has to look
        # at this summary before it ships. The fallback case belongs here because the row was produced
        # by a LESSER model than the job asked for - which is precisely the situation a reviewer would
        # want flagged, and it is how the downgrade surfaces in the UI rather than only in a log.
        manual_check=bool(output.get("manualCheck"))
        or bool(output.get("truncated"))
        or bool(output.get("bodyFallbackFrom")),
        row_start=row["start"],
        row_end=row["end"],
        row_category=row["category"],
        # Provenance, straight from summarize_row's output: which models wrote this row and the hash
        # of the prompt text they were given. Per-row rather than per-job because a job spans many
        # categories, so one job-level prompt hash cannot describe any individual summary.
        model=output.get("model"),
        title_model=output.get("titleModel"),
        audit_model=output.get("auditModel"),
        # And WHICH BACKEND served them, which the model name alone no longer answers: the served
        # name is identical on every pod we stand up, so it says nothing about where the row went.
        backend=output.get("backend"),
        prompt_fingerprint=output.get("promptFingerprint"),
        audit_fingerprint=output.get("auditFingerprint"),
        # At least one page of this row could not be READ, so its body carries a notice naming those
        # pages. True for BOTH shapes summarize_row produces - a row where nothing could be read (the
        # body IS the notice, `model` NULL) and a row summarized off its readable pages (notice
        # appended, `model` set) - so "which delivered documents lost pages?" is one query. See the
        # column comment for why this is a flag rather than a `model` sentinel.
        unreadable=bool(output.get("unreadablePages")),
        # An excluded records-review block sits after this row and its pages are named in the
        # body. Set from the same value that composed the sentence rather than by matching the
        # text, so the flag and the body can never disagree about whether a tag is there.
        embedded_review=bool(output.get("embeddedReviewPages")),
    )


# How many pages an upload's reading reads between two looks at its worker's lanes (one queue length
# per lane). On the test box five workers reading at once read about 20 pages each a minute, so an
# Identify waits about a minute for a worker, not a whole record's reading (2026-11-18: 10-40 min).
_LANE_CHECK_PAGES = 20


class _StepAside(Exception):
    """Raised out of an upload's reading when a job waits on its worker's lanes; carries how many
    pages the pass got through."""

    def __init__(self, read: int):
        super().__init__(read)
        self.read = read


def _step_aside_when_a_lane_waits(_stage, done, total) -> None:
    """The reading's progress hook: every ``_LANE_CHECK_PAGES`` pages, and never after the last,
    raise ``_StepAside`` when a job waits on a lane this worker serves."""
    from app.worker import fairness

    if done % _LANE_CHECK_PAGES or done >= total:
        return
    if fairness.lane_job_waiting(get_redis()):
        raise _StepAside(done)


def ocr_uploaded_document(document_id) -> None:
    """RQ entry, UNTRACKED (no ``jobs`` row): read every page of a just-uploaded record into the
    page-text store, with no model. Queued by the upload routes (``queues.enqueue_upload_ocr``).

    This is the same pass the segment job starts with (``_populate_page_text``), moved earlier: on
    the test box a 5,000-page record spent ~45 of its first minutes in Identify reading pages while
    the rented model server waited. Segment workers run it even while they wait for a silent model
    server, so a record uploaded with the server switched off is read before it is switched on.

    It steps aside for the reviewers. Every ``_LANE_CHECK_PAGES`` pages it asks whether a job waits
    on a lane this worker serves (``fairness.lane_job_waiting``); when one does, it stops, queues
    the rest of itself at the FRONT of the ``ocr`` queue and returns, and the worker's next turn
    takes that job (after an ``ocr`` job the round-robin order puts every lane before the ``ocr``
    queue). The next worker to free reads on, only the pages still missing (``populate_document``
    skips stored ones). Without this a worker held its turn for a whole record: on 2026-11-18 a
    reviewer uploaded 20 records and each Identify waited 10-40 minutes while all five segment
    workers read. The burst that reads uploads while the model server is silent serves no lanes,
    so a reading there never steps aside (it would be handed straight back, its pages in flight
    thrown away each time).

    Best effort, entirely: a record deleted before or during the pass, a missing binary or an
    unreadable file is logged and left for Identify, which reads whatever is still missing itself
    and reports an OCR or file problem to the reviewer through its own job. Logs ids only.
    """
    from app.services.page_text import populate_document

    with get_sessionmaker()() as session:
        document = session.get(Document, document_id)
        if document is None or not document.page_count:
            return
        page_count = document.page_count
        try:
            stored = populate_document(
                session,
                document.id,
                document.stored_path,
                page_count,
                progress=_step_aside_when_a_lane_waits,
            )
        except _StepAside as step:
            # A failed queue leaves the rest to Identify, which reads whatever is missing itself.
            queued = enqueue_upload_ocr(document_id, page_count, at_front=True)
            logger.info(
                "upload page reading of document %s stepped aside after %d page(s) for a job on "
                "this worker's lanes; the rest %s",
                document_id,
                step.read,
                "is queued first" if queued else "is left for Identify",
            )
            return
        except Exception:
            logger.warning("upload page reading failed for document %s", document_id, exc_info=True)
            return
    logger.info("upload page reading stored %d page(s) of document %s", stored, document_id)


def _populate_page_text(session, document, report) -> None:
    """OCR every page ONCE, before segmentation, so classify/dedup/summarize and any later re-run
    read stored text instead of re-extracting the same pages. Idempotent, so a re-segment pays
    nothing.

    Best-effort, with exactly two exceptions that must NOT be swallowed - see the handlers below.

    Imports ``populate_document`` itself rather than taking it from the caller: the caller's import
    statement binds two names and ``_stored_page_text`` still needs the other one, so narrowing that
    statement here keeps each user importing only what it uses.
    """
    from app.services.page_text import populate_document

    report("reading", 0, document.page_count or 0)
    try:
        populate_document(
            session,
            document.id,
            document.stored_path,
            document.page_count or 0,
            progress=report,  # so the bar moves and Stop is heard during the OCR pass
        )
    except OcrUnavailableError:
        # The ONE failure that best-effort must not cover. "Every reader falls back to extracting
        # on demand" is true of a transient failure and false of a missing binary: there is no
        # reader that can fall back, because nothing can extract. Swallowed, the document segments
        # with no text at all and the operator meets the problem downstream as a Vertex 400 that
        # names nothing about OCR. `_run` already turns this into a friendly "OCR" job error.
        raise
    except JobCancelled:
        # The reviewer pressed Stop, which now reaches here because `report` is threaded into the
        # pass above. It is a control-flow signal, not a failure: swallowed by the best-effort
        # handler below it would leave the stop unheard AND let segmentation run on, which is
        # the opposite of what making this pass interruptible was for.
        raise
    except Exception:
        logger.warning("page text population failed for %s", document.id, exc_info=True)


def _archive_review_rows(session, document, job) -> int:
    """Copy the document's current ReviewRows to ``replaced_review_rows``, tagged with ``job``.

    Read with a fresh SELECT rather than ``document.review_rows``: the relationship may already be
    loaded and stale in this session. Returns how many rows were kept. A document segmented for the
    first time has none, and nothing is written.
    """
    current = session.scalars(
        select(ReviewRow).where(ReviewRow.document_id == document.id).order_by(ReviewRow.idx)
    ).all()
    for row in current:
        session.add(
            ReplacedReviewRow(
                document_id=document.id,
                job_id=job.id,
                idx=row.idx,
                start=row.start,
                end=row.end,
                category=row.category,
                title=row.title,
                date=row.date,
                injury_date=row.injury_date,
                flag=row.flag,
                include=row.include,
                method=row.method,
            )
        )
    return len(current)


def _row_fields(idx, row) -> dict:
    """The columns `segment_rows` and `review_rows` share, from one draft row."""
    return {
        "idx": idx,
        "start": int(row["start"]),
        "end": int(row["end"]),
        "category": str(row["category"]),
        "title": str(row.get("title") or "-"),
        "date": str(row.get("date") or "-"),
        "injury_date": str(row.get("injury_date") or "-"),
        "flag": str(row.get("flag") or "-"),
        "suggest_merge": bool(row.get("suggest_merge")),
        # Which cascade path decided the category (#188). `.get`, not `[...]`: a row the
        # categorization pool never finished has no key, and NULL is the honest value for it.
        "method": row.get("method"),
    }


def _reviewer_rows(rows) -> list[dict]:
    """The draft the reviewer gets: ``rows``, with a QME/AME evaluation's pieces merged into it
    when AUTO_MERGE_EVALUATION_PIECES is on (`evaluation_pieces.auto_merge_evaluation_pieces`),
    then one visit's pieces merged when AUTO_MERGE_VISIT_PIECES is on
    (`visit_merge.auto_merge_visit_pieces`). The evaluation first: a visit dated inside its
    records review is part of the report, not a visit to merge with the next one."""
    settings = get_settings()
    if settings.auto_merge_evaluation_pieces:
        from app.services.evaluation_pieces import auto_merge_evaluation_pieces

        rows, stats = auto_merge_evaluation_pieces(rows)
        logger.info("auto evaluation merge: %s", stats)
    if not settings.auto_merge_visit_pieces:
        return rows
    # Imported here: the merge module pulls in the model seam, which most jobs never need.
    from app.services.visit_merge import auto_merge_visit_pieces

    merged, stats = auto_merge_visit_pieces(rows)
    logger.info("auto visit merge: %s", stats)
    return merged


def _store_segment_rows(session, document, job, rows) -> None:
    """Replace this document's ReviewRows with ``rows``, keeping an immutable SegmentRow copy.

    Both copies are built by ONE function (`_row_fields`), so the immutable model output and the
    editable reviewer copy cannot drift apart. They hold the same rows unless
    AUTO_MERGE_VISIT_PIECES is on: then the reviewer's copy has one visit's pieces merged, and the
    machine's copy keeps every piece - so every measurement of the draft stays honest, and "Split
    back" in the editor can restore a wrong merge from it.

    The rows being replaced are copied to ``replaced_review_rows`` first, in the same transaction,
    so a re-segment can no longer destroy reviewer corrections - see ``ReplacedReviewRow``.
    """
    _archive_review_rows(session, document, job)
    session.execute(delete(ReviewRow).where(ReviewRow.document_id == document.id))
    for idx, row in enumerate(rows):
        session.add(SegmentRow(job_id=job.id, **_row_fields(idx, row)))
    for idx, row in enumerate(_reviewer_rows(rows)):
        fields = _row_fields(idx, row)
        # include follows the category's summarize_default, which is a per-category DB flag -
        # see catalog.summarize_default_for for why the set is not what it looks like. It is NOT a
        # SegmentRow column, so it is passed only to the editable ReviewRow copy.
        session.add(
            ReviewRow(
                document_id=document.id,
                include=catalog.summarize_default_for(session, fields["category"]),
                **fields,
            )
        )


def segment_document(job_id) -> None:
    """RQ entry: segment the document -> SegmentRows (immutable model output) + ReviewRows (the
    editable copy that diverges as the human corrects it)."""
    from app.services.segment_engine import run_segmentation

    def work(session, job, report):
        from app.services.page_text import get_page_text

        document = session.get(Document, job.document_id)
        _populate_page_text(session, document, report)

        # Read page text from the store rather than re-OCRing: population above already did it.
        # Its own session is used because this runs on segmentation's thread pool and a Session is
        # not thread-safe - see the same rule in the summarize pool.
        def _stored_page_text(page):
            with get_sessionmaker()() as reader:
                return get_page_text(reader, document.id, page, pdf_path=document.stored_path)

        rows = run_segmentation(
            document.stored_path,
            document.page_count,
            progress=report,
            page_text_fn=_stored_page_text,
        )
        # Count what this replacement destroys BEFORE destroying it (#217). The reviewer IS warned
        # ("Re-running identification replaces the current document list AND your corrections"), so
        # this is not about consent - it is that afterwards nothing recorded that the corrections
        # existed. They are the only classification ground truth this project has and no more are
        # coming, so a measurement scored against them cannot currently tell "this document never
        # had corrections" from "this document's corrections were destroyed": 12 of 82 documents
        # have been re-segmented, up to 3 times each.
        prior = _prior_model_rows(session, document.id, job.id)
        lost = _lost_corrections(
            session.execute(
                select(ReviewRow.start, ReviewRow.end, ReviewRow.category).where(
                    ReviewRow.document_id == document.id
                )
            ).all(),
            prior,
        )
        _store_segment_rows(session, document, job, rows)

        # AFTER the replacement rows exist, not between the delete and the inserts - `audit` commits
        # its own row on this session, and committing in the gap would persist a document with no
        # rows at all if the process then died. Here the same commit carries the new row set, which
        # `_run` would otherwise only commit at the very end.
        #
        # Attributed to whoever asked for this re-segment. That used to be `document.user_id`, on the
        # grounds that `get_owned_document` had no admin bypass so the requester WAS the owner; it
        # has one now (an admin can fix another reviewer's record), so the job records who started
        # it. NULL - a job created before that column, or one the system queued itself - falls back
        # to the owner, which is what those jobs always were.
        if lost["rows"]:
            audit(
                session,
                "segment.rows_replaced",
                job.requested_by or document.user_id,
                document.id,
                detail=_replaced_rows_detail(lost, had_baseline=bool(prior)),
            )

        # Best-effort report header: auto-extract name/DOB/law firm so Review opens pre-filled. A
        # failure (429, empty OCR) must NOT fail identify - the rows are the primary output and the
        # reviewer can re-run extraction from the header bar. Logged ids-only, never the values.
        # The covering letter's fields `HEADER_PREFILL_FIELDS` turns on are filled only where empty,
        # so a re-identify keeps what the reviewer typed.
        from app.services.extraction import extract_header, prefill_letter_fields

        pages = list(range(1, min(15, document.page_count) + 1))
        try:
            header = extract_header(document.stored_path, pages)
            # A record put together from the files it arrived in has the name its uploader typed
            # (POST /api/documents/combine); only a record uploaded as one PDF takes the name read.
            if document.received_on is None:
                document.patient_first_name = header["first_name"]
                document.patient_last_name = header["last_name"]
            document.patient_dob = header["dob"]
            document.law_firm = header["lawfirm"]
            filled = prefill_letter_fields(document, header)
            if filled:
                logger.info("header letter fields filled for document %s: %s", document.id, filled)
        except Exception:
            logger.warning("header extraction skipped for document %s", document.id, exc_info=True)

    _run(job_id, work)


def classify_document(job_id) -> None:
    """RQ entry (P6 individual-records): classify each already-seeded ReviewRow by its first-page
    OCR, setting the category + review flag. Rows come pre-split from the aggregate merge, so this
    does NOT re-segment. OCR is best-effort per row (a missing/unreadable page degrades to
    title-only classification rather than failing the whole case)."""
    from app.services.classification import classify
    from app.services.page_text import get_page_text

    def work(session, job, report):
        document = session.get(Document, job.document_id)
        # EVERY row, not only the included ones. #84 scoped the DUPLICATE check to the rows a reviewer
        # chose for summary - which is right, and its commit message is entirely about dedup - but the
        # same `include.is_(True)` predicate landed on this query in the same diff, where it selects
        # nothing at all.
        #
        # The only producer of rows for a classify job is `aggregate_documents`, and it seeds every
        # row at category 100 with `include=summarize_default_for(session, "100")`. 100 is the one
        # category that is off by default, so every seeded row arrives `include=False` and the filter
        # returned an empty list: a combined upload was never categorized, every sub-record stayed in
        # General unchecked, and the job still reported done because `total` was 0.
        #
        # The contract is stated on the seeding line itself - "category 100 (General) seeds to
        # unchecked; classify_document re-derives per row" - and the loop below does exactly that,
        # reassigning `row.include` from the category it just decided. Filtering on the value this
        # function exists to REPLACE was the defect.
        rows = session.scalars(
            select(ReviewRow)
            .where(ReviewRow.document_id == job.document_id)
            .order_by(ReviewRow.idx)
        ).all()
        for i, row in enumerate(rows):
            report("categorizing", i, len(rows))
            try:
                # Stored text, extracted once by the segment job; OCRs on a miss so a document
                # segmented before the store existed still classifies.
                page_text = get_page_text(
                    session, document.id, row.start, pdf_path=document.stored_path
                )
            except Exception:
                page_text = ""  # best-effort: classify on the title alone if OCR is unavailable
            result = classify(row.title, page_text=page_text or None)
            row.category = result.category
            # Same provenance the segment path records, so a combined upload's rows are not the one
            # population the review filter cannot reason about (#188).
            row.method = result.method
            # Re-derive the summarize default for the (possibly new) category, before the reviewer
            # sees the row - so a category whose flag is off lands unchecked.
            row.include = catalog.summarize_default_for(session, result.category)
            if result.needs_review:
                row.flag = "x"
        report("categorizing", len(rows), len(rows))

    _run(job_id, work)


def _dismissed_cluster_sets(rows) -> set[frozenset[tuple[int, int]]]:
    """Which clusters the reviewer dismissed, keyed by their exact set of page ranges.

    Pure over the row list - no session, no query. It reads `dupe_group` and `dupe_dismissed`, which
    the end-of-run write-back later CLEARS, so it has to run before the OCR loop rather than beside
    the regrouping it feeds.
    """
    previous_groups: dict[int, list[ReviewRow]] = {}
    for row in rows:
        if row.dupe_group is not None:
            previous_groups.setdefault(row.dupe_group, []).append(row)
    dismissed_sets = set()
    for members in previous_groups.values():
        if any(member.dupe_dismissed for member in members):
            dismissed_sets.add(frozenset((member.start, member.end) for member in members))
    return dismissed_sets


def _ensure_row_source_text(session, document, row) -> int:
    """Read and persist a row's OCR text when it has none. Returns how often it counted unreadable.

    A COUNT, not a bool, and deliberately so. The blank-text increment sits inside the try whose
    `except` also increments, so a row whose warning call raises is counted TWICE today. Returning a
    bool would cap that at one - arguably a fix, but a behaviour change, and this refactor claims
    none.

    `document.id` is `job.document_id`: the caller loads the document with
    `session.get(Document, job.document_id)`, so the log lines name the document they always named.

    The import stays function-local. tests/test_jobs.py patches
    "app.services.page_text.get_row_text_with_report" by dotted path, which lands only while the name
    is re-bound on each call.
    """
    from app.services.page_text import get_row_text_with_report

    if (row.source_text or "").strip():
        return 0

    unreadable = 0
    try:
        # From the page store (populated once by the segment job), which keeps the errored-vs-blank
        # report intact while no longer re-OCRing pages segmentation already read. Falls back to
        # extracting any page the store lacks.
        text, ocr_report = get_row_text_with_report(
            session,
            document.id,
            range(row.start, row.end + 1),
            pdf_path=document.stored_path,
        )
        row.source_text = text
        # A row with no text can never cluster with anything (_jaccard returns 0.0 when either side
        # is empty), so it is invisible to the whole check rather than merely unmatched. Say so, and
        # say WHICH failure it was: pages that errored may be transient, pages that read blank are
        # films/photos/separators and will never yield words. Measured on a real 91-row record: 18
        # rows were structurally uncomparable and the run still reported success.
        if not text.strip():
            unreadable += 1
            logger.warning(
                "dedup could not read row %d (pages %d-%d) of document %s: "
                "%d page(s) errored, %d blank - it cannot match any duplicate",
                row.idx,
                row.start,
                row.end,
                document.id,
                len(ocr_report["errored"]),
                len(ocr_report["blank"]),
            )
    except Exception:
        unreadable += 1
        logger.warning("dedup OCR skipped a row on document %s", document.id, exc_info=True)
        row.source_text = row.source_text or ""
    return unreadable


def _split_confirmed_groups(members, similarity, groups) -> list[tuple[list[dict], float | None]]:
    """Pair each confirmed group with the similarity that actually describes it.

    The candidate's `similarity` is the minimum over every member the CLUSTERER put together,
    including the ones the model has just rejected. For a group carved out of a larger candidate that
    number describes documents not in the group, so recompute it. An untouched candidate is skipped:
    `group_similarity` would return the value it already has, by the same definition that produced it.

    `len(confirmed) == len(members)` asks the "untouched candidate" question by name. Do not simplify
    it to a truthiness check - that is a different question.
    """
    from app.services.dedup import group_similarity

    return [
        (
            confirmed,
            similarity if len(confirmed) == len(members) else group_similarity(confirmed),
        )
        for confirmed in groups
    ]


def _confirm_clusters(
    items, by_id, document_id, model_override
) -> list[tuple[list[dict], float | None]]:
    """Candidate clusters -> the ones confirmed as copies, each paired with its similarity.

    `by_id` maps a row id to the live ORM instance and is read here only to render page ranges for
    the log lines; the caller reuses the same mapping for the write-back, so it is built once and
    passed rather than rebuilt.

    The dedup imports stay function-local. tests/test_jobs.py patches
    "app.services.dedup.cluster_rows" by dotted path, which lands only while the name is re-bound on
    each call.
    """
    from app.services.dedup import cluster_rows

    confirmed_clusters = []
    for cluster in cluster_rows(items):
        for candidate in _admitted(cluster, by_id, document_id):
            confirmed_clusters.extend(_adjudicate(candidate, by_id, document_id, model_override))
    return confirmed_clusters


def _pages(members, by_id) -> str:
    """The members' page ranges for a log line: ids and pages only, never content."""
    return ", ".join(f"{by_id[m['id']].start}-{by_id[m['id']].end}" for m in members)


def _admitted(cluster, by_id, document_id) -> list[dict]:
    """The candidates the gate admits from ``cluster``, logging a rejection and what it recovered.

    A rejected cluster is judged again date by date (`dedup.admitted_candidates`): a chain across
    a visit series used to take a copy of one visit's note down with it.
    """
    from app.services.dedup import admitted_candidates

    admitted = admitted_candidates(cluster)
    if not (admitted and admitted[0] is cluster):
        _log_rejection(cluster, admitted, by_id, document_id)
    return admitted


def _log_rejection(cluster, recovered, by_id, document_id) -> None:
    """Log a cluster the gate rejected, then each same-date part recovered from it."""
    members = cluster["members"]
    # No shared date, or a shared date with neither title nor category agreeing, and the content
    # is not near-identical: a recurring form series, not copies. Rejected without spending a
    # confirm call.
    logger.info(
        "dedup rejected a %d-member candidate on document %s (similarity %s, pages %s): "
        "date plus title-or-category did not agree",
        len(members),
        document_id,
        cluster["similarity"],
        _pages(members, by_id),
    )
    for part in recovered:
        logger.info(
            "dedup kept a %d-member same-date part of that %d-member candidate on document %s "
            "(similarity %s, pages %s)",
            len(part["members"]),
            len(members),
            document_id,
            part["similarity"],
            _pages(part["members"], by_id),
        )


def _adjudicate(
    candidate, by_id, document_id, model_override
) -> list[tuple[list[dict], float | None]]:
    """One admitted candidate -> its confirmed groups, each paired with its similarity."""
    from app.services.dedup import confirm_groups, spans_dates

    members, similarity = candidate["members"], candidate["similarity"]
    pages = _pages(members, by_id)
    # Above dupe_model_override the text has already settled it. Skipping the call both saves
    # quota and removes the confirm step's silent-discard failure mode, which is the one way a
    # real duplicate can vanish with no trace anywhere.
    #
    # This reads `similarity` - the closure MINIMUM - and must keep doing so. The gate now also
    # admits a cluster whose every EDGE cleared the override, which is a weaker statement: a chain
    # A~B~C says nothing about A against C. Letting that provenance skip the confirm call would
    # accept a whole chain wholesale with nothing adjudicating it.
    #
    # Never across dates (`spans_dates`): there high similarity is a visit form filled in again,
    # as often as a re-scan, and reviewers dismissed 101 of 109 such skipped groups.
    if similarity is not None and similarity >= model_override and not spans_dates(members):
        logger.info(
            "dedup accepted a %d-member candidate on document %s by similarity %s "
            "(pages %s); confirm call skipped",
            len(members),
            document_id,
            similarity,
            pages,
        )
        return [(members, similarity)]
    groups = confirm_groups(members)
    if len(groups) > 1:
        # The event #213 is about. Logged because it is otherwise invisible: before this, every
        # group after the first was dropped without a line anywhere.
        logger.info(
            "dedup found %d separate duplicate groups in one %d-member candidate on "
            "document %s (sizes %s, pages %s)",
            len(groups),
            len(members),
            document_id,
            [len(g) for g in groups],
            pages,
        )
    if not groups:
        # Previously invisible: the candidate was dropped with no record, so a reported miss
        # could not be explained from the logs at all.
        logger.warning(
            "dedup discarded a %d-member candidate on document %s after confirm "
            "(similarity %s, pages %s): the model judged them distinct documents",
            len(members),
            document_id,
            similarity,
            pages,
        )
    groups = groups + _near_copies_kept(members, groups, by_id, document_id)
    return _split_confirmed_groups(members, similarity, groups)


def _near_copies_kept(members, groups, by_id, document_id) -> list[list[dict]]:
    """With `dupe_show_near_copies` on, the near-identical copies the model left out of ``groups``
    (`dedup.near_copies`), each logged; otherwise none. Off by default."""
    from app.services.dedup import near_copies

    if not get_settings().dupe_show_near_copies:
        return []
    kept = near_copies(members, groups)
    for group in kept:
        logger.info(
            "dedup kept a %d-member near-identical group on document %s the model judged "
            "distinct (pages %s)",
            len(group),
            document_id,
            _pages(group, by_id),
        )
    return kept


def dedup_document(job_id) -> None:
    """RQ entry: OCR every ReviewRow once (persist source_text), cluster likely-duplicate
    sub-documents by content, confirm each candidate with one cheap model call, and store a shared
    `dupe_group` + similarity per confirmed set. Advisory/precompute: it never edits summaries - it
    only annotates rows for the Duplicates review.

    Scope is the rows the reviewer CHECKED for summarization (include=True), so a document nobody will
    summarize is never OCR'd or clustered. This runs on demand from the Duplicates tab rather than
    automatically after identify, so by the time it runs the reviewer's selection is real.

    It used to cover EVERY row, because General and Depositions are unchecked by default and that is
    where re-scanned cover letters and exhibit lists live. Depositions became checked by default
    (2026-08-06), leaving General as the only off-by-default category, and that residual gap was
    ACCEPTED: a row the reviewer excluded will not be summarized, so a duplicate among excluded rows
    cannot reach a client. Recorded rather than silently dropped, because it IS a real narrowing.

    A consequence worth knowing: a keep-one resolution excludes the copies it just found, so a later
    re-check cannot resurrect a cluster the reviewer already collapsed. That is the settled answer
    staying settled, not a loss.

    Dismissed clusters ("not duplicates") are re-examined, but the dismissal is re-applied when the
    new cluster holds exactly the same copies - so a settled answer stays quiet while a cluster that
    gains or loses a copy is a fresh question. The grouping is rewritten in ONE transaction at the
    end, so a run that dies during OCR leaves the previous clusters intact rather than emptying the
    tab.
    """
    import gc

    def work(session, job, report):
        settings = get_settings()
        document = session.get(Document, job.document_id)
        rows = session.scalars(
            select(ReviewRow)
            .where(ReviewRow.document_id == job.document_id, ReviewRow.include.is_(True))
            .order_by(ReviewRow.idx)
        ).all()
        total = len(rows)

        # Captured BEFORE anything is rewritten, so the answer can be re-applied below to a cluster
        # holding exactly the same copies.
        dismissed_sets = _dismissed_cluster_sets(rows)

        # OCR each row's pages once (persist). The existing grouping is deliberately left in place:
        # a run that dies here must not empty the Duplicates tab, so clearing happens in one
        # transaction after clustering. Per-page OCR + gc keeps memory flat on a large record.
        unreadable = 0
        for i, row in enumerate(rows):
            report("deduping", i, total)
            unreadable += _ensure_row_source_text(session, document, row)
            session.commit()
            gc.collect()
        report("deduping", total, total)
        if unreadable:
            logger.warning(
                "dedup on document %s compared %d of %d sub-documents; %d could not be read",
                job.document_id,
                total - unreadable,
                total,
                unreadable,
            )

        # Candidate clusters (content similarity) -> confirm each is truly the same document ->
        # assign a shared per-document group number to the confirmed members.
        items = [
            {
                "id": row.id,
                "title": row.title,
                "date": row.date,
                # Category joins the gate as an ALTERNATIVE to a shared title (see duplicate_gate).
                "category": row.category,
                "text": row.source_text or "",
            }
            for row in rows
        ]
        by_id = {row.id: row for row in rows}
        confirmed_clusters = _confirm_clusters(
            items, by_id, job.document_id, settings.dupe_model_override
        )

        # Everything below is one transaction: the old grouping is dropped and the new one written
        # together, so the tab never shows a half-rewritten state (and a crash above changed nothing).
        # `dupe_primary` is NOT cleared - it is the reviewer's "this is the copy I kept", and
        # _store_rows already resets it when a row's page range changes.
        session.execute(
            update(ReviewRow)
            .where(ReviewRow.document_id == job.document_id)
            .values(dupe_group=None, dupe_dismissed=False, dupe_similarity=None)
            .execution_options(synchronize_session="fetch")
        )
        for group_no, (confirmed, similarity) in enumerate(confirmed_clusters, start=1):
            members = [by_id[member["id"]] for member in confirmed]
            # Same copies as a cluster the reviewer dismissed -> keep it dismissed; a cluster that
            # gained or lost a copy is a new question and surfaces for review.
            dismissed = frozenset((row.start, row.end) for row in members) in dismissed_sets
            for row in members:
                row.dupe_group = group_no
                row.dupe_similarity = similarity
                row.dupe_dismissed = dismissed
        session.commit()

    _run(job_id, work)


def _seed_row_text(session, document_id: str, rows) -> None:
    """Give each row its `unreadable_pages`, and its `source_text` where the page-text store covers
    the row completely and read every page cleanly.

    Without the seeding, summarize was the ONE stage of the four that store exists for that still
    re-OCR'd from the PDF - segmentation, classify and dedup all read it - so a record summarized
    without a duplicate check first paid a SECOND full OCR pass over pages already extracted. That is
    the normal path, not an edge case (issue #125). The module's own estimate of the duplication is
    ~45 minutes on a 1500-page record.

    Three rules that look like details and are not:

    - **Partial cover must NOT be reused.** A row with one errored page re-extracts, because
      summarizing from some of a row's pages with nothing saying so is the failure this pipeline
      treats as unrecoverable - and re-extracting also preserves the retry that turns a transient
      Tesseract timeout into a readable page.
    - **Category 9 (depositions) is skipped deliberately.** summarize_row re-reads them through the
      marking extractor, because a transcript model handed concatenated text cannot see where a page
      ends, and the store holds unmarked text. It ignores `source_text` for category 9 anyway.
    - `unreadable_pages` is a SEED, not the answer. A row that re-extracts in summarize_row overrides
      it, which matters because an errored page is often a transient timeout a later attempt reads
      fine. What the seed buys is the case that cannot re-ask: a row reusing the duplicate check's
      stored text.

    Byte-identical to what the fallback would produce: page_text._extract reads through the same
    ocr.extract_pages_with_report, one page at a time, and both paths concatenate with no separator.
    So this changes WHEN the OCR happens, never what the model is given.
    """
    stored_pages = {
        page_text.page: page_text
        for page_text in session.scalars(
            select(PageText).where(PageText.document_id == document_id)
        )
    }
    failed_pages = sorted(p for p, pt in stored_pages.items() if not pt.extract_ok)
    for row in rows:
        row["unreadable_pages"] = [
            page for page in failed_pages if int(row["start"]) <= page <= int(row["end"])
        ]
    for row in rows:
        if row.get("source_text") or str(row["category"]) == "9":
            continue
        pages = range(int(row["start"]), int(row["end"]) + 1)
        covered = [stored_pages.get(page) for page in pages]
        readable = [pt for pt in covered if pt is not None and pt.extract_ok]
        if covered and len(readable) == len(covered):
            row["source_text"] = "".join(pt.text or "" for pt in readable)


def _summary_key(summary: Summary) -> tuple:
    """A summary's row identity, the key it is reconciled and placed by."""
    return (int(summary.row_start), int(summary.row_end), str(summary.row_category))


def _reconcile_summaries(session, document_id: str, wanted: set) -> dict[tuple, list[Summary]]:
    """Keep the first persisted Summary of each visit of each still-wanted row; delete the stale and
    duplicate. Returns each kept row's summaries in visit order.

    Reconciled by ROW IDENTITY `(start, end, category)`, which is what makes a resume cheap: a row
    whose summary survives is reused with its reviewer edits intact. Never touches summaries for rows
    still in the set, so edits survive a resume or a re-run.

    A row whose pages record several visits has one summary per visit (`Summary.part`), so a
    duplicate is the same row AND the same part. Keyed by the row alone, a resume kept one visit and
    deleted the others as duplicates of it. Taken in insertion order, so "first persisted" is what
    is kept.

    The caller commits - the transaction boundary is its business, not this helper's.
    """
    existing: dict[tuple, list[Summary]] = {}
    seen: set[tuple] = set()
    for summary in session.scalars(
        select(Summary).where(Summary.document_id == document_id).order_by(Summary.id)
    ).all():
        key = _summary_key(summary)
        visit = (key, int(summary.part or 0))
        # A notice-only row is deleted rather than reused, so "summarize again" re-reads its pages
        # instead of skipping them as done - see _is_retryable_notice.
        if key in wanted and visit not in seen and not _is_retryable_notice(summary):
            seen.add(visit)
            existing.setdefault(key, []).append(summary)
        else:
            session.delete(summary)
    for summaries in existing.values():
        summaries.sort(key=lambda summary: int(summary.part or 0))
    return existing


class _Placement:
    """Where each summary goes in the delivered order: by row, then by visit.

    `Summary.idx` is a summary's position in that order, and the Summaries tab addresses a summary by
    it. A row that records one visit takes its row's position - exactly what idx always was, so a
    record with no split page is numbered as it always was. A row of several visits takes as many
    positions, and every summary after it moves down by the visits beyond its first.

    Held for the length of one summarize run because rows FINISH in any order: a split row can land
    after the rows below it already have their numbers, and `make_room` then moves those down."""

    def __init__(self, rows, existing: dict[tuple, list[Summary]]):
        self._position = {
            (int(row["start"]), int(row["end"]), str(row["category"])): i
            for i, row in enumerate(rows)
        }
        # Row position -> how many visits that row has beyond its first.
        self._extra = {
            self._position[key]: len(summaries) - 1
            for key, summaries in existing.items()
            if key in self._position and len(summaries) > 1
        }

    def first_idx(self, position: int) -> int:
        """The idx of the first visit of the row at ``position``."""
        return position + sum(extra for row, extra in self._extra.items() if row < position)

    def make_room(self, session, document_id: str, position: int, visits: int) -> int:
        """Reserve ``visits`` consecutive positions for the row at ``position`` and return the first.

        Only a row of several visits moves anything: every summary from the first reserved position
        on belongs to a row after this one, and moves down by the visits beyond the first. ONE
        UPDATE, not a row-by-row rewrite, because a long record can carry a thousand summaries. The
        caller commits."""
        first = self.first_idx(position)
        if visits > 1:
            session.execute(
                update(Summary)
                .where(Summary.document_id == document_id, Summary.idx >= first)
                .values(idx=Summary.idx + (visits - 1))
            )
            self._extra[position] = visits - 1
        return first


def _store_row_summaries(session, job, placement: _Placement, positioned_row, visits) -> None:
    """Add one Summary per visit of a finished row, in its place in the delivered order.

    ``positioned_row`` is ``(position, row)`` as the pool reports it; ``visits`` is
    `summarize_engine.visit_outputs` of the row's output - one entry for an ordinary row. The
    caller commits, so the visits of one row land together."""
    position, row = positioned_row
    first = placement.make_room(session, job.document_id, position, len(visits))
    for part, visit in enumerate(visits):
        session.add(_build_summary(job, first + part, row, visit, part))


def _pending_rows(rows, existing: dict[tuple, list[Summary]], placement: _Placement):
    """The rows still needing a summary, repositioning the reused ones to the current row order.

    Reposition rather than rewrite: a reused summary keeps the reviewer's edits, and only its place
    in the delivered order changes. Mutates `Summary.idx` on those rows - the CALLER commits, because
    the transaction boundary belongs to the job, not to this helper.
    """
    pending: list[tuple[int, dict]] = []
    for i, row in enumerate(rows):
        key = (int(row["start"]), int(row["end"]), str(row["category"]))
        reused = existing.get(key)
        if reused:
            first = placement.first_idx(i)
            for offset, summary in enumerate(reused):
                if summary.idx != first + offset:
                    summary.idx = first + offset
            continue
        pending.append((i, row))
    return pending


def _prompts_for_rows(session, pending) -> dict[str, str]:
    """One prompt per distinct category, resolved UP FRONT.

    The DB session is not thread-safe, so the catalog must never be read from inside the worker pool.
    Resolving here is what keeps that true.
    """
    prompt_by_cat: dict[str, str] = {}
    for _, row in pending:
        cat = str(row["category"])
        if cat not in prompt_by_cat:
            prompt_by_cat[cat] = catalog.get_prompt(session, "summary", cat)
    return prompt_by_cat


@dataclass
class _SummarizeRun:
    """Everything one summarize attempt accumulates as its rows complete.

    These were separate locals inside `summarize_document`'s `work()`. They are grouped because they
    are READ TOGETHER to decide how the job ends, and that decision encodes two fixed incidents: a
    refusing model that must end the job rather than pause into the same refusal, and an outcome that
    used to depend on which rows happened to finish first. The comments at the give-up and pause
    branches carry the detail; keeping the values in one place is what stops a later reader treating
    them as independent dials.

    Mutable by design - matching `Classification` rather than the frozen dataclasses under
    `services/llm`, because accumulating as futures complete is the entire purpose.
    """

    total: int
    done_count: int = 0
    # The document this attempt belongs to. Context for the failure log lines, not an accumulator:
    # a worker log is read without the job in front of you, so every line names its document.
    document_id: str = ""
    # Permanent per-row failures, surfaced to the reviewer as {idx, pages, reason}. Non-PHI.
    attention_rows: list[dict] = field(default_factory=list)
    # Transient per-row failures. Reported only when the run gives up on the document entirely.
    refused_rows: list[dict] = field(default_factory=list)
    # At least one row failed transiently -> retry the rest on resume.
    transient_left: bool = False
    # Consecutive transient failures. A SUCCESS RESETS THIS; losing that reset makes the pause fire
    # earlier, which cancels rows that had not started and leaves them unsummarized.
    consecutive_transient: int = 0
    transient_failures: int = 0
    should_pause: bool = False
    # Successes in THIS attempt, not the document's total: a resumed job carries earlier rows in
    # `done_count`, and the question here is whether the model is answering NOW. A notice-only row
    # does not count - no model call was made for it.
    generated: int = 0
    # Set when the give-up threshold is reached; promoted to `giveup_exc` after the loop only if
    # nothing succeeded in the meantime, so rows already running still get to answer.
    giveup_candidate: Exception | None = None
    giveup_exc: Exception | None = None

    def finish(self, settings) -> None:
        """Decide how this attempt ends and raise the signal that says so. Returns only when every
        row was summarized, which `_run` then marks done.

        Retryable rows outstanding -> pause + auto-resume (transient wins over permanent this cycle;
        permanents resurface once transient pressure clears). Otherwise, if only permanent failures
        remain -> needs attention. Otherwise every row is summarized -> done.

        Promote the candidate first, now that every row which actually STARTED has reported. A
        success arriving after the threshold is proof the model answers, so the job pauses and
        retries the rows that were skipped instead of ending - which is what the give-up guard was
        always for.

        **The give-up check MUST precede the pause check.** `transient_left` was set by the very
        failures that triggered the give-up, so the pause branch would otherwise win and we would be
        back to job 1000173 grinding for 96 minutes. A model that admitted nothing ends the job
        rather than pausing, because a resume replays the same refusal.
        """
        if self.giveup_candidate is not None and self.generated == 0:
            self.giveup_exc = self.giveup_candidate

        if self.giveup_exc is not None:
            raise JobNeedsAttention(
                f"{user_facing_message(self.giveup_exc)} No sub-documents could be summarized, so "
                "the job stopped rather than retrying.",
                self.attention_rows + self.refused_rows,
            )
        if self.should_pause or self.transient_left:
            raise JobPaused(
                delay=settings.summarize_resume_delay, done=self.done_count, total=self.total
            )
        if self.attention_rows:
            n = len(self.attention_rows)
            raise JobNeedsAttention(
                f"{n} of {self.total} document{'s' if n != 1 else ''} could not be summarized. "
                "Review, correct, or exclude them, then summarize again.",
                self.attention_rows,
            )

    def record_success(self, output) -> None:
        """One row summarized. The caller has already persisted it; this is the bookkeeping.

        A NOTICE row does NOT count towards `generated`. No model call was made for it, so counting
        it would satisfy the `generated == 0` give-up guard on a document whose every real row is
        being refused, and the job would pause and auto-resume into the same refusal instead of
        ending - the 96-minute grind that guard exists to prevent.

        Resetting `consecutive_transient` is load-bearing, and until 2026-09-11 nothing asserted it:
        the pause fires on CONSECUTIVE failures, so without this reset the streak reaches the
        threshold earlier, cancels rows that had not started, and leaves them unsummarized. See
        `test_a_success_between_failures_resets_the_pause_streak`.
        """
        self.done_count += 1
        if not output.get("noticeOnly"):
            self.generated += 1
        self.consecutive_transient = 0

    def record_transient(self, exc, i, row, settings, futures) -> str:
        """A row failed transiently. Update the tallies, stop SUBMITTING when a threshold is
        reached, and return "stop" only when the loop must stop DRAINING as well.

        Returns "continue" in every other case, including after a give-up - see below, that is the
        whole point of it.
        """
        self.transient_left = True
        self.consecutive_transient += 1
        self.transient_failures += 1
        self.refused_rows.append(
            {"idx": i, "pages": f"{row['start']}-{row['end']}", "reason": reason_for(exc)}
        )
        # Checked BEFORE the pause below, and the order is the whole point: both dials ship at 3, so
        # whichever runs first decides between ending the job and auto-resuming into the same refusal
        # until RQ's cap kills it.
        if (
            self.generated == 0
            and self.transient_failures >= settings.summarize_giveup_after_failures
            and self.giveup_candidate is None
        ):
            self.giveup_candidate = exc
            for pending_future in futures:
                pending_future.cancel()  # skip not-yet-started rows
            # DELIBERATELY NOT "stop". Every row is submitted up front, so rows are already RUNNING
            # here and cancel() cannot stop them. Ending on the spot threw their results away unread,
            # which made the choice between ENDING the job and PAUSING it depend on whether the
            # failures happened to complete before a success. Measured at 5 lanes: the same test
            # passed on 3 of 6 runs and failed on the other 3. So stop submitting, keep draining what
            # already started, and decide after the loop - deterministic at any lane count.
            #
            # This does NOT bound the number of model calls a refusing document costs, and neither
            # did the break it replaced. Because every row is submitted up front, stopping only
            # stopped READING results; the calls were already queued either way. cancel() skips a row
            # only if it has not STARTED, so how much is saved depends entirely on how slowly the
            # model fails. Bounding the spend needs bounded SUBMISSION (waves, or a stop flag checked
            # inside the work item), which changes the worker's shape and is not this fix.
            return "continue"
        if self.consecutive_transient >= settings.summarize_pause_after:
            # Reachable IMMEDIATELY AFTER the give-up above. Once giveup_candidate is set that guard
            # can never fire again, and it returns without resetting consecutive_transient - which is
            # already at the threshold, because both dials ship at 3. So the very next transient
            # failure lands here.
            #
            # Stopping the drain here abandoned every row still RUNNING. A success among them was
            # never read, so `generated` stayed 0, the post-loop promotion fired, and `giveup_exc` is
            # checked BEFORE `should_pause` - so a document where a row did summarize ended as
            # needs_attention instead of pausing. That is the same completion-order dependence,
            # arriving by the sibling path.
            #
            # SCOPED to the case where a candidate is pending, and deliberately so. With no candidate
            # the outcome is a pause either way, and a discarded success only costs a re-summarize on
            # resume - waste, not a wrong answer. Draining unconditionally also CHANGED behaviour
            # where summarize_pause_after is set below summarize_giveup_after_failures: reading the
            # extra failures can then reach the give-up threshold and end a job that used to pause,
            # which test_summarize_pauses_and_schedules_resume_on_transient caught. Both dials ship
            # at 3 so that ordering does not arise in production, but this fix has no business
            # changing it.
            if not self.should_pause:
                for pending_future in futures:
                    pending_future.cancel()  # skip not-yet-started rows
            self.should_pause = True
            if self.giveup_candidate is None:
                return "stop"
        return "continue"

    def record_permanent(self, exc, i, row) -> None:
        """A row failed permanently (blank OCR, auth, per-day quota). Name it for the reviewer.

        Carries no PHI - idx, page range and reason only.
        """
        self.attention_rows.append(
            {"idx": i, "pages": f"{row['start']}-{row['end']}", "reason": reason_for(exc)}
        )

    def record_failure(self, exc, i, row, settings, futures) -> str:
        """Classify one row's failure, record it, and say whether the drain must STOP.

        Returns "stop" only when the drain loop must end; "continue" in every other case, including
        after a give-up - `record_transient` owns that distinction and the reasoning for it.

        This dispatch used to sit in the loop body. Moving it here leaves the loop with one decision
        per row instead of four branches. Neither branch changed: the transient path still reports
        the consecutive count, and the permanent path still carries `exc_info`. Both log lines name
        the document because a worker log is read without the job in front of you.
        """
        if classify_failure(exc) == "transient":
            decision = self.record_transient(exc, i, row, settings, futures)
            logger.warning(
                "summarize row %d transient failure on document %s (%d in a row)",
                i,
                self.document_id,
                self.consecutive_transient,
            )
            return decision
        self.record_permanent(exc, i, row)
        logger.warning(
            "summarize row %d permanent failure on document %s",
            i,
            self.document_id,
            exc_info=True,
        )
        return "continue"


def _mark_reviewed_before(session, document_id) -> None:
    """Highlight the entries the patient's earlier-finished records already summarized
    (`services/previous_reviews.py`), counting this run as finished now. Best effort: the summaries
    are already stored, so a failure here is logged and never fails the run."""
    from app.services.previous_reviews import mark_reviewed_before

    try:
        document = session.get(Document, document_id)
        marked = mark_reviewed_before(
            session, document, done_at=datetime.now(UTC).replace(tzinfo=None)
        )
        session.commit()
        logger.info("document %s: %d summaries reviewed in an earlier record", document_id, marked)
    except Exception as exc:  # noqa: BLE001 - the highlight never costs a finished run
        session.rollback()
        logger.warning(
            "could not mark earlier reviews on document %s: %s", document_id, type(exc).__name__
        )


def _mark_page_checks(session, document_id) -> None:
    """Store what each summary's pages say about it - hard to read, pages missing
    (`services/summary_checks.py`) - for the Summaries tab's "Needs a look" flag. Best effort,
    like `_mark_reviewed_before`: the summaries are stored already."""
    from app.services.summary_checks import mark_page_checks

    try:
        document = session.get(Document, document_id)
        flagged = mark_page_checks(session, document)
        session.commit()
        logger.info("document %s: %d summaries need a look for their pages", document_id, flagged)
    except Exception as exc:  # noqa: BLE001 - the flag never costs a finished run
        session.rollback()
        logger.warning(
            "could not check the pages of document %s: %s", document_id, type(exc).__name__
        )


def _summarize_work(session, job, report) -> None:
    from app.services.summarize_engine import (
        page_phrase,
        standalone_studies_from_rows,
        summarize_row,
        visit_outputs,
    )
    from app.services.visit_merge import seed_title_pages

    settings = get_settings()
    document = session.get(Document, job.document_id)
    rows = [
        row.as_row()
        for row in session.scalars(
            select(ReviewRow)
            .where(ReviewRow.document_id == job.document_id, ReviewRow.include.is_(True))
            .order_by(ReviewRow.idx)
        ).all()
    ]
    total = len(rows)
    wanted = {(int(r["start"]), int(r["end"]), str(r["category"])) for r in rows}

    _seed_row_text(session, job.document_id, rows)
    _seed_embedded_review_pages(session, job.document_id, rows)
    seed_title_pages(session, job.document_id, rows)

    existing = _reconcile_summaries(session, job.document_id, wanted)
    session.commit()

    placement = _Placement(rows, existing)
    pending = _pending_rows(rows, existing, placement)
    session.commit()

    run = _SummarizeRun(total=total, done_count=total - len(pending), document_id=job.document_id)
    report("summarizing", run.done_count, run.total)
    if not pending:
        _mark_reviewed_before(session, job.document_id)
        _mark_page_checks(session, job.document_id)
        return  # everything already summarized -> _run marks done

    prompt_by_cat = _prompts_for_rows(session, pending)

    pdf_path, model = document.stored_path, job.model
    # The three models come from the JOB, resolved once when it was created, so a config change
    # mid-run cannot split one delivered document across two models. `or job.model` is what makes
    # a job created before 2026-08-06 behave exactly as it did: those jobs used one model for all
    # three calls, and their new columns are NULL rather than back-filled with a guess.
    title_model = job.title_model or job.model
    audit_model = job.audit_model or job.model

    pool_timeout = settings.pool_timeout(document.page_count)
    with ThreadPoolExecutor(max_workers=settings.pipeline_workers) as pool:
        futures = {
            pool.submit(
                summarize_row,
                pdf_path,
                row,
                model,
                prompt_by_cat[str(row["category"])],
                # E-08 document-set context, derived from the FULL included row set rather than
                # `pending`: a study already summarized on an earlier attempt still stands as its
                # own sub-document, so a resumed run must give the same context as the first.
                standalone_studies=standalone_studies_from_rows(rows, exclude=row),
                title_model=title_model,
                audit_model=audit_model,
            ): (i, row)
            for i, row in pending
        }
        try:
            for future in drain_pool(futures, pool_timeout):
                if future.cancelled():
                    # A row we skipped after deciding to stop submitting. `as_completed` yields
                    # cancelled futures too, and `.result()` on one raises CancelledError, which
                    # would otherwise be classified as a permanent per-row failure and reported
                    # to the reviewer as a document that could not be summarized.
                    continue
                i, row = futures[future]
                try:
                    output = future.result()
                except Exception as exc:
                    if run.record_failure(exc, i, row, settings, futures) == "stop":
                        break
                    continue
                # Success: persist immediately so a later failure never loses this row. One
                # summary per visit when the row's pages record several, committed together so a
                # crash can never leave a row with only some of its visits.
                _store_row_summaries(session, job, placement, (i, row), visit_outputs(output))
                session.commit()
                run.record_success(output)
                report("summarizing", run.done_count, total)
                if output.get("noticeOnly"):
                    # The row IS delivered, carrying a notice - and the job still ends
                    # needs_attention naming it. Two signals for two audiences: the banner asks
                    # the reviewer to re-run text recognition or exclude the row before
                    # delivering, the notice tells the reader what happened if it ships anyway.
                    # Dropping the banner would remove their last chance to recover a transient
                    # OCR failure, since it is the only thing today that says a page was lost.
                    #
                    # Recorded AFTER the summary is committed, so a notice row is both persisted
                    # and reported; `run.attention_rows` carries no PHI, only idx, pages and reason.
                    run.attention_rows.append(
                        {
                            "idx": i,
                            "pages": f"{row['start']}-{row['end']}",
                            "reason": (
                                "The text recognizer could not read "
                                f"{page_phrase(output['unreadablePages'])}, so this "
                                "sub-document was delivered with a note in place of a summary. "
                                "Re-run it to try again, or exclude it."
                            ),
                        }
                    )
        except PoolTimeout as pt:
            # A stalled pool near the wall-clock wall: pause and let the outstanding rows retry
            # on the next resume (pending is recomputed by row identity), never hang.
            #
            # BOTH flags, and they are NOT interchangeable. For the final outcome the check is
            # `should_pause or transient_left`, so setting `should_pause` here changes nothing
            # observable - breaking it leaves every test green, verified 2026-09-11. But
            # `should_pause` is NOT redundant inside the loop, where it gates whether pending
            # rows get cancelled. Collapsing these two looks safe and is not.
            run.transient_left = True
            run.should_pause = True
            logger.warning(
                "summarize pool timed out after %ss on document %s; %d row(s) will retry",
                pool_timeout,
                job.document_id,
                len(pt.unfinished),
            )

    # Before `finish`, which raises for a paused or needs-attention run: every summary stored so far
    # is marked, and a resumed run marks again at its own end.
    _mark_reviewed_before(session, job.document_id)
    _mark_page_checks(session, job.document_id)
    run.finish(settings)


def summarize_document(job_id) -> None:
    """RQ entry: summarize the included ReviewRows -> Summary rows, RESUMABLY (item 7).

    Per-row: each Summary is persisted the moment it succeeds, so a mid-run failure never loses
    completed work. Skip-done: a row whose (start, end, category) already has a Summary is REUSED
    (its reviewer edits preserved) and only re-positioned to the current order - so auto-resume, a
    manual re-click, and post-crash recovery all only pay for the missing rows. A run that ends
    with retryable rows left raises JobPaused (auto-resume after a fixed delay, forever); a run
    whose only failures are permanent (blank OCR, auth, per-day quota) raises JobNeedsAttention,
    keeping every successful summary. The "Re-summarize all" path clears summaries in the route
    first, so nothing is reused here.
    """
    _run(job_id, _summarize_work)
