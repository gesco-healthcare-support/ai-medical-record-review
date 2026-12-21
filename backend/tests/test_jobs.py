"""P4a: the job service (one-active-job invariant + enqueue routing) and the worker state machine.

The invariant + state-machine tests run against docker Postgres (the partial-unique index is a
real DB constraint); the pipeline itself (run_segmentation / summarize_row) is MOCKED so no torch
or Vertex call is needed. Test users use the pytest-auth- prefix so conftest cleans them + their
jobs/rows.
"""

import datetime
import time
import uuid

import pytest
from sqlalchemy import select

from app.auth.password import MrrPasswordHelper
from app.config import Settings, get_settings
from app.db import get_sessionmaker
from app.errors import EmptyExtractionError, OcrUnavailableError
from app.models import Document, Job, PageText, ReviewRow, SegmentRow, Summary, User
from app.services import catalog, jobs
from app.worker.queues import queue_for, worker_fn
from app.worker.tasks import _run, dedup_document, segment_document, summarize_document
from tests.conftest import lanes, unique_test_email


def _make_user_and_doc(page_count: int = 2) -> str:
    """Insert a test user + a document (no file on disk needed for these tests); return doc id."""
    with get_sessionmaker()() as session:
        user = User(
            email=unique_test_email(),
            name="Jobs",
            password=MrrPasswordHelper().hash("Str0ng#pw1"),
            active=True,
        )
        session.add(user)
        session.flush()
        document = Document(
            id=str(uuid.uuid4()),
            user_id=user.id,
            original_filename="synthetic.pdf",
            stored_path="/nonexistent/synthetic.pdf",
            sha256="0" * 64,
            page_count=page_count,
        )
        session.add(document)
        session.commit()
        return document.id


def test_queue_routing_maps_kind_to_queue_and_task():
    assert queue_for("segment", 7).name == "segment:7"
    assert queue_for("summarize", 7).name == "summarize:7"
    assert worker_fn("segment").endswith("tasks.segment_document")
    assert worker_fn("summarize").endswith("tasks.summarize_document")


def test_classify_and_dedup_keep_riding_their_task_queue():
    # The user lane is orthogonal to the task split: classify still needs the torch image and dedup
    # still does not, so adding lanes must not move either onto the wrong worker.
    assert queue_for("classify", 7).name == "segment:7"
    assert queue_for("dedup", 7).name == "summarize:7"


def test_a_job_with_no_owner_falls_back_to_the_base_queue():
    # A document with no user has nowhere else to go, and jobs enqueued before lanes existed sit on
    # the bare name. Every worker listens to it, so neither is stranded.
    assert queue_for("segment").name == "segment"
    assert queue_for("segment", None).name == "segment"


def test_worker_listens_to_the_base_plus_one_lane_per_user():
    # WHEN a worker starts, THE SYSTEM SHALL listen to the base queue AND one lane per user, so a
    # pre-lane job is still claimed and each user has a lane of their own.
    from app.worker.queues import lanes_for

    assert lanes_for("segment", [2, 3, 4]) == ["segment", "segment:2", "segment:3", "segment:4"]
    assert lanes_for("segment", []) == ["segment"]
    # Duplicate ids collapse; the base is never repeated as a lane.
    assert lanes_for("summarize", [3, 3]) == ["summarize", "summarize:3"]


def test_the_worker_dequeues_round_robin_not_by_priority():
    """The whole point of lanes. RQ's default Worker reads its queues in STRICT PRIORITY order, so
    listing user lanes on it would starve whichever user sorts last - the head-of-line bug this
    change exists to remove, with extra steps. RoundRobinWorker rotates instead."""
    import inspect

    from rq.worker import RoundRobinWorker, Worker

    from app.worker import __main__ as worker_main

    source = inspect.getsource(worker_main.main)
    assert "RoundRobinWorker(" in source
    assert "Worker(" not in source.replace("RoundRobinWorker(", "")
    # It must still be a Worker, so work(with_scheduler=True) keeps firing delayed summarize resumes
    # (verified live: the scheduler lock is acquired after the class swap).
    assert issubclass(RoundRobinWorker, Worker)
    assert "with_scheduler" in inspect.signature(Worker.work).parameters


class _FakeWorker:
    """Captures how main() builds its worker, so the entrypoint is testable without blocking on work()."""

    last: dict = {}

    def __init__(self, queues, connection=None, **kwargs):
        _FakeWorker.last = {"names": [q.name for q in queues], "kwargs": kwargs}

    def work(self, **kwargs):
        _FakeWorker.last["work_kwargs"] = kwargs


def test_the_entrypoint_expands_lanes_and_passes_the_scheduler_through(monkeypatch):
    # Asserted on what main() actually BUILDS rather than on its source text, which also covers the
    # entrypoint itself - nothing else in the suite calls it.
    from app.worker import __main__ as worker_main

    monkeypatch.setattr(worker_main, "RoundRobinWorker", _FakeWorker)
    monkeypatch.setattr(worker_main, "_user_ids", lambda: [2, 3])
    worker_main.main(["summarize"])

    assert _FakeWorker.last["names"] == ["summarize", "summarize:2", "summarize:3"]
    # with_scheduler must survive the class swap: delayed summarize resumes depend on it.
    assert _FakeWorker.last["work_kwargs"] == {"with_scheduler": True}


def test_the_entrypoint_waits_for_the_model_server_before_building_its_worker(monkeypatch):
    """A worker takes no job until the model server has passed: the wait comes BEFORE the RQ worker
    exists, so nothing can be dequeued meanwhile and queued jobs simply stay queued."""
    from app.worker import __main__ as worker_main

    order = []

    class _Recording(_FakeWorker):
        def __init__(self, queues, connection=None, **kwargs):
            order.append("worker built")
            super().__init__(queues, connection, **kwargs)

    monkeypatch.setattr(
        "app.services.llm.preflight.wait_for_backends", lambda: order.append("waited")
    )
    monkeypatch.setattr(worker_main, "RoundRobinWorker", _Recording)
    monkeypatch.setattr(worker_main, "_user_ids", lambda: [2])
    worker_main.main(["summarize"])
    assert order == ["waited", "worker built"]


def test_the_entrypoint_serves_both_bases_when_given_no_arguments(monkeypatch):
    from app.worker import __main__ as worker_main

    monkeypatch.setattr(worker_main, "RoundRobinWorker", _FakeWorker)
    monkeypatch.setattr(worker_main, "_user_ids", lambda: [4])
    worker_main.main([])
    # A segment worker also reads uploaded records' pages (the ocr queue, no lanes).
    assert _FakeWorker.last["names"] == [
        "segment",
        "segment:4",
        "summarize",
        "summarize:4",
        "ocr",
    ]


def test_the_entrypoint_rejects_an_unknown_queue(monkeypatch):
    from app.worker import __main__ as worker_main

    monkeypatch.setattr(worker_main, "RoundRobinWorker", _FakeWorker)
    monkeypatch.setattr(worker_main, "_user_ids", lambda: [])
    with pytest.raises(SystemExit):
        worker_main.main(["nonesuch"])


def test_no_users_still_yields_a_workable_base_queue(monkeypatch):
    from app.worker import __main__ as worker_main

    monkeypatch.setattr(worker_main, "RoundRobinWorker", _FakeWorker)
    monkeypatch.setattr(worker_main, "_user_ids", lambda: [])
    worker_main.main(["segment"])
    assert _FakeWorker.last["names"] == ["segment", "ocr"]


def test_the_user_lookup_fails_soft(monkeypatch):
    """A worker that refuses to boot because it could not list users is worse than one serving fewer
    lanes - a transient DB blip at startup would otherwise stop the whole pipeline."""
    from app.worker import __main__ as worker_main

    def boom(*a, **k):
        raise RuntimeError("connection refused")

    monkeypatch.setattr("app.db.get_sessionmaker", boom)
    assert worker_main._user_ids() == []


def test_serving_a_lane_moves_it_to_the_back_of_the_order():
    """The rotation itself, not just the class name: after a queue is served it goes to the BACK, so
    the next dequeue starts from the following lane. A default Worker never reorders, which is exactly
    how the last-listed user starves. Demonstrated end to end in the fairness check on 2026-07-31:
    with one worker and a 5-job backlog, a default Worker ran the second user's job 6th of 6 while
    RoundRobinWorker ran it 2nd."""
    from rq import Queue
    from rq.worker import RoundRobinWorker

    from app.worker.queues import get_redis

    redis = get_redis()
    names = ["segment", "segment:2", "segment:3"]
    worker = RoundRobinWorker([Queue(n, connection=redis) for n in names], connection=redis)
    worker._ordered_queues = list(worker.queues)
    worker.reorder_queues(reference_queue=worker._ordered_queues[0])
    assert [q.name for q in worker._ordered_queues] == ["segment:2", "segment:3", "segment"]
    worker.reorder_queues(reference_queue=worker._ordered_queues[0])
    assert [q.name for q in worker._ordered_queues] == ["segment:3", "segment", "segment:2"]


def test_enqueue_routes_a_job_onto_its_owners_lane():
    # WHEN a job is enqueued, THE SYSTEM SHALL place it on the lane of the document's OWNER, so one
    # tester's backlog cannot serialise another's (measured: a 427-second unstarted wait).
    doc_id = _make_user_and_doc()
    with get_sessionmaker()() as session:
        owner = session.get(Document, doc_id).user_id
    queue = queue_for("segment", owner)
    queue.empty()
    base = queue_for("segment")
    base.empty()
    try:
        with get_sessionmaker()() as session:
            jobs.enqueue(session, doc_id, "segment", model="m", prompt_version="1")
        assert queue.name == f"segment:{owner}"
        assert queue.count == 1
        # And NOT on the shared base queue, which would reintroduce the blocking.
        assert base.count == 0
    finally:
        queue.empty()


def test_two_users_land_on_separate_lanes():
    # The invariant that makes head-of-line blocking impossible: two owners, two queues.
    doc_a, doc_b = _make_user_and_doc(), _make_user_and_doc()
    with get_sessionmaker()() as session:
        owner_a = session.get(Document, doc_a).user_id
        owner_b = session.get(Document, doc_b).user_id
    queue_a, queue_b = queue_for("segment", owner_a), queue_for("segment", owner_b)
    queue_a.empty()
    queue_b.empty()
    try:
        with get_sessionmaker()() as session:
            jobs.enqueue(session, doc_a, "segment", model="m", prompt_version="1")
            jobs.enqueue(session, doc_b, "segment", model="m", prompt_version="1")
        assert queue_a.name != queue_b.name
        assert queue_a.count == 1
        assert queue_b.count == 1
    finally:
        queue_a.empty()
        queue_b.empty()


def test_create_job_sets_queued_and_document_status():
    doc_id = _make_user_and_doc()
    with get_sessionmaker()() as session:
        job = jobs.create_job(session, doc_id, "segment", model="m", prompt_version="1")
        assert job.state == "queued"
        assert session.get(Document, doc_id).status == "segmenting"


def test_a_job_records_the_build_sha_of_the_image_that_created_it(monkeypatch):
    # WHEN a job is created, THE SYSTEM SHALL record the commit the running image was built from.
    # The prompt fingerprint covers prompt TEXT only; the templates that assemble a prompt and the
    # per-row blocks appended after that fingerprint is computed are CODE, and this is what
    # attributes them. Read from settings at call time, so a rebuilt image is picked up without a
    # code change.
    monkeypatch.setattr(get_settings(), "build_sha", "deadbee")
    doc_id = _make_user_and_doc()
    with get_sessionmaker()() as session:
        job = jobs.create_job(session, doc_id, "segment", model="m", prompt_version="1")
        assert job.build_sha == "deadbee"


def test_an_unstamped_build_is_labelled_unknown_rather_than_guessed():
    # WHEN an image is built without the GIT_SHA arg, THE SYSTEM SHALL default to "unknown". A
    # plausible-looking default would be a lie recorded as data, and the point of the stamp is that
    # it never asserts a commit it cannot know. NULL is reserved for jobs created before the column
    # existed - a different fact, and deliberately not backfilled.
    assert Settings.model_fields["build_sha"].default == "unknown"


def test_one_active_job_per_document_conflicts():
    doc_id = _make_user_and_doc()
    # First job (one "process") commits a queued row.
    with get_sessionmaker()() as session_a:
        jobs.create_job(session_a, doc_id, "segment", model="m", prompt_version="1")
    # A second create_job (a separate session/process) must conflict via the DB index -> 409.
    with get_sessionmaker()() as session_b, pytest.raises(jobs.JobConflict):
        jobs.create_job(session_b, doc_id, "summarize", model="m", prompt_version="1")


def test_a_job_for_a_missing_document_is_refused_not_reported_as_a_conflict():
    # WHEN create_job is called for a document id that does not exist, THE SYSTEM SHALL raise
    # LookupError naming the id and SHALL NOT add a job. `dedup` is the load-bearing kind: it moves
    # no document status, so nothing touched the missing row before the commit, and the foreign-key
    # failure came back through `except IntegrityError` as a false "a job is already active".
    missing_id = str(uuid.uuid4())
    with get_sessionmaker()() as session:
        with pytest.raises(LookupError, match=missing_id):
            jobs.create_job(session, missing_id, "dedup", model="m", prompt_version="1")
        assert session.scalars(select(Job).where(Job.document_id == missing_id)).first() is None


def test_run_marks_done_and_advances_status():
    doc_id = _make_user_and_doc()
    with get_sessionmaker()() as session:
        job_id = jobs.create_job(session, doc_id, "segment", model="m", prompt_version="1").id

    ran = []

    def work(session, job, report):
        report("segmenting", 1, 2)
        ran.append(True)

    _run(job_id, work)
    assert ran == [True]
    with get_sessionmaker()() as session:
        assert session.get(Job, job_id).state == "done"
        assert session.get(Document, doc_id).status == "reviewing"


def test_run_marks_error_with_a_friendly_message():
    doc_id = _make_user_and_doc()
    with get_sessionmaker()() as session:
        job_id = jobs.create_job(session, doc_id, "summarize", model="m", prompt_version="1").id

    def work(session, job, report):
        raise OcrUnavailableError("no tesseract on this host")

    _run(job_id, work)
    with get_sessionmaker()() as session:
        job = session.get(Job, job_id)
        assert job.state == "error"
        assert "OCR" in job.error  # friendly, never the raw technical detail
        assert session.get(Document, doc_id).status == "error"


def test_segment_document_persists_segment_and_review_rows(monkeypatch):
    import app.services.page_text as page_text_mod
    import app.services.segment_engine as se

    # This document has no file on disk, and the page-text pass now PROPAGATES a config failure
    # instead of swallowing it (Poppler cannot open a nonexistent path). Stub the pass out: this test
    # is about row persistence, not OCR, and the OCR failure modes have their own dedicated tests.
    monkeypatch.setattr(page_text_mod, "populate_document", lambda *a, **k: 0)

    def _row(start, category):
        return {
            "start": start,
            "end": start,
            "category": category,
            "title": "A",
            "date": "-",
            "injury_date": "-",
            "flag": "-",
            "suggest_merge": False,
        }

    monkeypatch.setattr(
        se,
        "run_segmentation",
        lambda pdf_path, total_pages, progress=None, page_text_fn=None: [
            _row(1, "1"),
            _row(2, "100"),
        ],
    )
    doc_id = _make_user_and_doc()
    with get_sessionmaker()() as session:
        job_id = jobs.create_job(session, doc_id, "segment", model="m", prompt_version="1").id

    segment_document(job_id)
    with get_sessionmaker()() as session:
        assert session.get(Job, job_id).state == "done"
        review = session.scalars(
            select(ReviewRow).where(ReviewRow.document_id == doc_id).order_by(ReviewRow.idx)
        ).all()
        segment = session.scalars(select(SegmentRow).where(SegmentRow.job_id == job_id)).all()
        assert [r.category for r in review] == ["1", "100"]
        assert len(segment) == 2
        # include follows the category summarize_default: cat 1 on, General (100) off. Uses 100
        # rather than Depositions (9) because 9 became on-by-default on 2026-08-06 - with two
        # on-by-default categories this would pass even if include were hardcoded True.
        assert review[0].include is True
        assert review[1].include is False


def test_segment_document_stores_the_method_on_both_row_tables(monkeypatch):
    """WHEN segmentation classifies a row, THE SYSTEM SHALL persist its method to BOTH tables.

    `segment_rows` is the immutable model output and is what every measurement behind #144/#188 was
    taken against, precisely because a reviewer cannot have edited it; `review_rows` is what the
    editor reads. One `fields` dict feeds both, so they must not be allowed to diverge.

    A row with no method (the pool never finished it, so `_categorize` never ran) stores NULL rather
    than failing the job - the row still exists and is still General, which is the whole point of
    that degradation path.
    """
    import app.services.page_text as page_text_mod
    import app.services.segment_engine as se

    monkeypatch.setattr(page_text_mod, "populate_document", lambda *a, **k: 0)

    def _row(start, category, method):
        row = {
            "start": start,
            "end": start,
            "category": category,
            "title": "A",
            "date": "-",
            "injury_date": "-",
            "flag": "-",
            "suggest_merge": False,
        }
        if method is not None:
            row["method"] = method
        return row

    monkeypatch.setattr(
        se,
        "run_segmentation",
        lambda pdf_path, total_pages, progress=None, page_text_fn=None: [
            _row(1, "1", "rules"),
            _row(2, "100", "llm+embedding"),
            _row(3, "100", None),
        ],
    )
    doc_id = _make_user_and_doc(page_count=3)
    with get_sessionmaker()() as session:
        job_id = jobs.create_job(session, doc_id, "segment", model="m", prompt_version="1").id

    segment_document(job_id)
    with get_sessionmaker()() as session:
        assert session.get(Job, job_id).state == "done"
        review = session.scalars(
            select(ReviewRow).where(ReviewRow.document_id == doc_id).order_by(ReviewRow.idx)
        ).all()
        segment = session.scalars(
            select(SegmentRow).where(SegmentRow.job_id == job_id).order_by(SegmentRow.idx)
        ).all()
        assert [r.method for r in review] == ["rules", "llm+embedding", None]
        assert [r.method for r in segment] == ["rules", "llm+embedding", None]


def test_classify_document_stores_the_method_it_just_derived(monkeypatch):
    """The combined-upload path re-derives the category per row, so it must record the path too.

    Without this, a record assembled from several uploads would carry categories with no provenance
    while a segmented one carried both - and the review filter would behave differently on the two.
    """
    import app.services.classification as classification
    from app.services.classification import Classification
    from app.worker.tasks import classify_document

    monkeypatch.setattr(
        classification,
        "classify",
        lambda title, page_text=None: Classification(
            "100", "low", "llm-disagree", needs_review=True
        ),
    )
    doc_id = _make_user_and_doc(page_count=2)
    with get_sessionmaker()() as session:
        for idx in range(2):
            session.add(
                ReviewRow(
                    document_id=doc_id,
                    idx=idx,
                    start=idx + 1,
                    end=idx + 1,
                    category="100",
                    title="-",
                    date="-",
                    injury_date="-",
                    flag="-",
                    include=True,
                )
            )
        session.commit()
        job_id = jobs.create_job(session, doc_id, "classify", model="m", prompt_version="1").id

    classify_document(job_id)
    with get_sessionmaker()() as session:
        rows = session.scalars(
            select(ReviewRow).where(ReviewRow.document_id == doc_id).order_by(ReviewRow.idx)
        ).all()
        assert [r.method for r in rows] == ["llm-disagree", "llm-disagree"]


def test_summarize_document_persists_summaries(monkeypatch):
    import app.services.summarize_engine as se

    monkeypatch.setattr(
        se,
        "summarize_row",
        lambda pdf_path, row, model=None, prompt=None, standalone_studies=None, **_kw: {
            "summaryTitle": "T (Pages 1-1)",
            "summaryDate": "-",
            "summaryText": "body",
            "manualCheck": "",
            "sourceText": "x",
        },
    )
    doc_id = _make_user_and_doc()
    with get_sessionmaker()() as session:
        session.add(
            ReviewRow(
                document_id=doc_id,
                idx=0,
                start=1,
                end=1,
                category="1",
                title="A",
                date="-",
                injury_date="-",
                flag="-",
                include=True,
            )
        )
        session.commit()
        job_id = jobs.create_job(session, doc_id, "summarize", model="m", prompt_version="1").id

    summarize_document(job_id)
    with get_sessionmaker()() as session:
        job = session.get(Job, job_id)
        assert job.state == "done"
        assert job.progress()["attention"] is None  # a clean run carries no failure detail
        summaries = session.scalars(select(Summary).where(Summary.document_id == doc_id)).all()
        assert len(summaries) == 1
        assert summaries[0].title == "T (Pages 1-1)"
        assert summaries[0].manual_check is False


def test_summarize_document_flags_a_truncated_summary_for_manual_check(monkeypatch):
    """A reply the model cut at the token cap is stored flagged, so the reviewer sees the chip on a
    summary that stops mid-sentence instead of trusting it as complete."""
    import app.services.summarize_engine as se

    monkeypatch.setattr(
        se,
        "summarize_row",
        lambda pdf_path, row, model=None, prompt=None, standalone_studies=None, **_kw: {
            "summaryTitle": "T (Pages 1-1)",
            "summaryDate": "-",
            "summaryText": "body cut off mid-sen",
            "manualCheck": "",
            "truncated": True,
            "sourceText": "x",
        },
    )
    doc_id = _make_user_and_doc()
    with get_sessionmaker()() as session:
        session.add(
            ReviewRow(
                document_id=doc_id,
                idx=0,
                start=1,
                end=1,
                category="1",
                title="A",
                date="-",
                injury_date="-",
                flag="-",
                include=True,
            )
        )
        session.commit()
        job_id = jobs.create_job(session, doc_id, "summarize", model="m", prompt_version="1").id

    summarize_document(job_id)
    with get_sessionmaker()() as session:
        summaries = session.scalars(select(Summary).where(Summary.document_id == doc_id)).all()
        assert len(summaries) == 1
        assert summaries[0].manual_check is True


def test_summarize_document_preserves_row_order_under_parallelism(monkeypatch):
    """Rows summarize on a thread pool; an inverse-sleep mock finishes them out of order, yet the
    persisted Summary set must stay in idx (document) order."""
    import time

    import app.services.summarize_engine as se

    def fake_summarize(pdf_path, row, model=None, prompt=None, standalone_studies=None, **_kw):
        time.sleep(0.02 * (4 - int(row["start"])))  # higher start finishes first
        return {
            "summaryTitle": f"T{row['start']} (Pages {row['start']}-{row['end']})",
            "summaryDate": "-",
            "summaryText": f"body{row['start']}",
            "manualCheck": "",
            "sourceText": "x",
        }

    monkeypatch.setattr(se, "summarize_row", fake_summarize)
    doc_id = _make_user_and_doc(page_count=3)
    with get_sessionmaker()() as session:
        for idx in range(3):
            session.add(
                ReviewRow(
                    document_id=doc_id,
                    idx=idx,
                    start=idx + 1,
                    end=idx + 1,
                    category="1",
                    title="A",
                    date="-",
                    injury_date="-",
                    flag="-",
                    include=True,
                )
            )
        session.commit()
        job_id = jobs.create_job(session, doc_id, "summarize", model="m", prompt_version="1").id

    summarize_document(job_id)
    with get_sessionmaker()() as session:
        summaries = session.scalars(
            select(Summary).where(Summary.document_id == doc_id).order_by(Summary.idx)
        ).all()
        assert [s.idx for s in summaries] == [0, 1, 2]
        assert [s.title for s in summaries] == [
            "T1 (Pages 1-1)",
            "T2 (Pages 2-2)",
            "T3 (Pages 3-3)",
        ]


def test_enqueue_dispatches_to_the_right_queue():
    doc_id = _make_user_and_doc()
    queue = lanes("segment")
    queue.empty()
    try:
        with get_sessionmaker()() as session:
            jobs.enqueue(session, doc_id, "segment", model="m", prompt_version="1")
        assert queue.count == 1
        assert queue.jobs[0].func_name.endswith("segment_document")
    finally:
        queue.empty()  # don't leave a job for a real worker to pick up


def test_recover_orphans_interrupts_a_dead_job():
    """A DB job stuck 'running' with no RQ counterpart (its worker died) is interrupted."""
    from app.worker.recovery import recover_orphans

    doc_id = _make_user_and_doc()
    with get_sessionmaker()() as session:
        job = jobs.create_job(session, doc_id, "segment", model="m", prompt_version="1")
        job.state = "running"  # a (now-dead) worker had started it; no RQ record remains
        session.commit()
        job_id = job.id

    with get_sessionmaker()() as session:
        assert recover_orphans(session) >= 1
    with get_sessionmaker()() as session:
        assert session.get(Job, job_id).state == "interrupted"
        assert session.get(Document, doc_id).status == "interrupted"


def test_recover_orphans_leaves_a_healthy_job():
    """A DB job whose RQ counterpart is still queued (a live worker will run it) is left alone."""
    from app.worker.recovery import recover_orphans

    doc_id = _make_user_and_doc()
    with get_sessionmaker()() as session:
        job_id = jobs.create_job(session, doc_id, "segment", model="m", prompt_version="1").id

    # Any real queue will do: RQ job ids are GLOBAL (rq:job:{id}), not per-queue, so recovery
    # correlates by id and never enumerates queues - which is why per-user lanes leave it untouched.
    queue = queue_for("segment")
    # A real RQ job whose id matches the DB job -> recover_orphans sees it queued (healthy).
    queue.enqueue("app.worker.tasks.segment_document", job_id, job_id=str(job_id))
    try:
        with get_sessionmaker()() as session:
            recover_orphans(session)
        with get_sessionmaker()() as session:
            assert session.get(Job, job_id).state == "queued"  # untouched
    finally:
        queue.empty()


# --- resumable summarize (item 7) ---------------------------------------------------------------


def _doc_with_summarize_rows(n: int, category: str = "1") -> tuple[str, int]:
    """A document with n included ReviewRows (start=end=idx+1) + a queued summarize job."""
    doc_id = _make_user_and_doc(page_count=n)
    with get_sessionmaker()() as session:
        for idx in range(n):
            session.add(
                ReviewRow(
                    document_id=doc_id,
                    idx=idx,
                    start=idx + 1,
                    end=idx + 1,
                    category=category,
                    title="A",
                    date="-",
                    injury_date="-",
                    flag="-",
                    include=True,
                )
            )
        session.commit()
        job_id = jobs.create_job(session, doc_id, "summarize", model="m", prompt_version="1").id
    return doc_id, job_id


def _ok_output(row) -> dict:
    return {
        "summaryTitle": f"T{row['start']} (Pages {row['start']}-{row['end']})",
        "summaryDate": "-",
        "summaryText": f"body{row['start']}",
        "manualCheck": "",
        "sourceText": "x",
    }


def test_the_worker_hands_each_row_the_records_other_diagnostic_studies(monkeypatch):
    """E-08: WHEN a record holds standalone diagnostic studies, THE SYSTEM SHALL pass their titles
    with every row it summarizes, so a sub-document carrying a records review can tell which studies
    are already summarized in their own right. A study is never listed against itself."""
    import app.services.summarize_engine as se

    seen: dict[int, list] = {}

    def fake(pdf_path, row, model=None, prompt=None, standalone_studies=None, **_kw):
        seen[int(row["start"])] = standalone_studies
        return _ok_output(row)

    monkeypatch.setattr(se, "summarize_row", fake)

    doc_id = _make_user_and_doc(page_count=3)
    with get_sessionmaker()() as session:
        for idx, (category, title) in enumerate(
            [("3", "MRI OF THE KNEE"), ("3", "CT OF THE HEAD"), ("13", "QME REPORT")]
        ):
            session.add(
                ReviewRow(
                    document_id=doc_id,
                    idx=idx,
                    start=idx + 1,
                    end=idx + 1,
                    category=category,
                    title=title,
                    date="-",
                    injury_date="-",
                    flag="-",
                    include=True,
                )
            )
        session.commit()
        job_id = jobs.create_job(session, doc_id, "summarize", model="m", prompt_version="1").id

    summarize_document(job_id)

    assert [study["title"] for study in seen[3]] == ["MRI OF THE KNEE", "CT OF THE HEAD"]
    assert [study["title"] for study in seen[1]] == ["CT OF THE HEAD"]  # itself excluded


def test_summarize_persists_per_row_and_reuses_done_on_rerun(monkeypatch):
    """Skip-done by row identity: an existing summary is reused (its edit preserved), only the
    missing row is generated, and it is positioned to the current row order."""
    import app.services.summarize_engine as se

    calls: list[int] = []

    def fake(pdf_path, row, model=None, prompt=None, standalone_studies=None, **_kw):
        calls.append(int(row["start"]))
        return _ok_output(row)

    monkeypatch.setattr(se, "summarize_row", fake)

    doc_id, job_id = _doc_with_summarize_rows(2)
    with get_sessionmaker()() as session:  # a prior run already summarized row identity (1,1,"1")
        session.add(
            Summary(
                document_id=doc_id,
                job_id=job_id,
                idx=0,
                title="OLD",
                date="-",
                text="old body",
                edited_text="reviewer edit",
                row_start=1,
                row_end=1,
                row_category="1",
            )
        )
        session.commit()

    summarize_document(job_id)
    assert calls == [2]  # row 1 reused (skipped); only row 2 generated
    with get_sessionmaker()() as session:
        assert session.get(Job, job_id).state == "done"
        summaries = session.scalars(
            select(Summary).where(Summary.document_id == doc_id).order_by(Summary.idx)
        ).all()
        assert len(summaries) == 2
        assert summaries[0].title == "OLD"  # reused, not regenerated
        assert summaries[0].edited_text == "reviewer edit"  # edit preserved
        assert summaries[0].idx == 0


def test_summarize_pauses_and_schedules_resume_on_transient(monkeypatch):
    """Sustained transient 429 -> stop, keep progress, schedule a delayed resume, state=paused
    (NOT error); the document stays in-flight ('summarizing')."""
    from google.genai import errors

    import app.services.summarize_engine as se
    from app.worker import tasks as tasks_mod

    def fake(pdf_path, row, model=None, prompt=None, standalone_studies=None, **_kw):
        raise errors.ClientError(429, {"error": {"code": 429, "message": "rate limited, retry"}})

    monkeypatch.setattr(se, "summarize_row", fake)

    scheduled: dict = {}

    class _FakeQueue:
        def enqueue_in(self, td, fn, arg, job_timeout=None, on_stopped=None, on_failure=None):
            scheduled["delay"] = td.total_seconds()
            scheduled["arg"] = arg
            # A resumed summarize is the longest-running job here and the likeliest to be force
            # stopped, so the resume dispatch MUST carry the finalizers too.
            scheduled["on_stopped"] = on_stopped
            scheduled["on_failure"] = on_failure
            return type("_J", (), {"id": "rq-resume-1"})()

    monkeypatch.setattr(tasks_mod, "queue_for", lambda kind, user_id=None: _FakeQueue())
    monkeypatch.setattr(get_settings(), "summarize_pause_after", 1)
    monkeypatch.setattr(get_settings(), "summarize_resume_delay", 60)

    doc_id, job_id = _doc_with_summarize_rows(3)
    summarize_document(job_id)

    with get_sessionmaker()() as session:
        job = session.get(Job, job_id)
        assert job.state == "paused"
        assert job.rq_job_id == "rq-resume-1"
        assert session.get(Document, doc_id).status == "summarizing"
        assert session.scalars(select(Summary).where(Summary.document_id == doc_id)).all() == []
    assert scheduled["delay"] == 60
    assert str(scheduled["arg"]) == str(job_id)
    # Without these the resumed run is the one job a force stop cannot finalize, leaving the
    # document wedged until the API restarts.
    assert scheduled["on_stopped"] is not None
    assert scheduled["on_failure"] is not None


class _NoopQueue:
    """A queue_for stand-in for tests where SCHEDULING a resume is the wrong outcome: a wrong
    result then fails on the assertion below rather than on a missing Redis."""

    def enqueue_in(self, td, fn, arg, job_timeout=None, on_stopped=None, on_failure=None):
        return type("_J", (), {"id": "rq-resume-unexpected"})()


def test_summarize_gives_up_when_no_row_ever_succeeds(monkeypatch):
    """A model that admits nothing ends the job in ONE pass instead of pausing into an endless
    resume cycle. Zero successes is the discriminator: it is what 0/8 admission looks like, and it
    is what a transient blip with some rows getting through does not."""
    from google.genai import errors

    import app.services.summarize_engine as se
    from app.errors import GENERIC_USER_MESSAGE
    from app.worker import tasks as tasks_mod

    def fake(pdf_path, row, model=None, prompt=None, standalone_studies=None, **_kw):
        raise errors.ClientError(429, {"error": {"code": 429, "message": "rate limited, retry"}})

    monkeypatch.setattr(se, "summarize_row", fake)
    monkeypatch.setattr(tasks_mod, "queue_for", lambda kind, user_id=None: _NoopQueue())
    # A high pause threshold so the GIVE-UP is what ends this job, not the pre-existing pause path.
    monkeypatch.setattr(get_settings(), "summarize_pause_after", 99)
    monkeypatch.setattr(get_settings(), "summarize_giveup_after_failures", 3)

    doc_id, job_id = _doc_with_summarize_rows(8)
    summarize_document(job_id)

    with get_sessionmaker()() as session:
        job = session.get(Job, job_id)
        assert job.state == "needs_attention"
        # The reviewer must learn the AI service was unavailable, not read the generic message that
        # made job 1000173 unreadable for 96 minutes.
        assert "AI service" in (job.error or "")
        assert GENERIC_USER_MESSAGE not in (job.error or "")
        assert session.scalars(select(Summary).where(Summary.document_id == doc_id)).all() == []


def test_summarize_does_not_give_up_once_a_row_has_succeeded(monkeypatch):
    """WHILE at least one row has succeeded, sustained transient failures stay a PAUSE: rows are
    getting through, so the model is not refusing everything and the rest deserve their retry."""
    from google.genai import errors

    import app.services.summarize_engine as se
    from app.worker import tasks as tasks_mod

    def fake(pdf_path, row, model=None, prompt=None, standalone_studies=None, **_kw):
        if int(row["start"]) == 1:
            return _ok_output(row)
        raise errors.ClientError(429, {"error": {"code": 429, "message": "rate limited, retry"}})

    scheduled: dict = {}

    class _FakeQueue:
        def enqueue_in(self, td, fn, arg, job_timeout=None, on_stopped=None, on_failure=None):
            scheduled["delay"] = td.total_seconds()
            return type("_J", (), {"id": "rq-resume-1"})()

    monkeypatch.setattr(se, "summarize_row", fake)
    monkeypatch.setattr(tasks_mod, "queue_for", lambda kind, user_id=None: _FakeQueue())
    monkeypatch.setattr(get_settings(), "summarize_pause_after", 99)
    monkeypatch.setattr(get_settings(), "summarize_giveup_after_failures", 3)

    doc_id, job_id = _doc_with_summarize_rows(8)
    summarize_document(job_id)

    with get_sessionmaker()() as session:
        job = session.get(Job, job_id)
        assert job.state == "paused"  # NOT needs_attention: one row proved the model answers
        summaries = session.scalars(select(Summary).where(Summary.document_id == doc_id)).all()
        # the good row is kept
        assert len(summaries) == 1
        assert summaries[0].row_start == 1
    assert scheduled["delay"] == get_settings().summarize_resume_delay


def test_a_success_between_failures_resets_the_pause_streak(monkeypatch):
    """The pause fires on CONSECUTIVE transient failures, so a success in between must clear the
    count.

    Nothing asserted this before: breaking the reset left all six summarize outcome tests green,
    because the job pauses either way. What changes is WHEN it pauses, and therefore how many rows
    are cancelled before they ever run - so the cost of losing the reset is records that are not
    summarized, which no existing assertion could see.

    One lane, so completion order is submission order; with the shipped five the streak is a race.
    """
    from google.genai import errors

    import app.services.summarize_engine as se
    from app.worker import tasks as tasks_mod

    def fake(pdf_path, row, model=None, prompt=None, standalone_studies=None, **_kw):
        if int(row["start"]) % 2 == 0:
            return _ok_output(row)
        raise errors.ClientError(429, {"error": {"code": 429, "message": "rate limited, retry"}})

    class _FakeQueue:
        def enqueue_in(self, td, fn, arg, job_timeout=None, on_stopped=None, on_failure=None):
            return type("_J", (), {"id": "rq-resume-streak"})()

    monkeypatch.setattr(se, "summarize_row", fake)
    monkeypatch.setattr(tasks_mod, "queue_for", lambda kind, user_id=None: _FakeQueue())
    monkeypatch.setattr(get_settings(), "pipeline_workers", 1)
    monkeypatch.setattr(get_settings(), "summarize_pause_after", 2)
    # High, so the give-up path cannot be what ends this job.
    monkeypatch.setattr(get_settings(), "summarize_giveup_after_failures", 99)

    doc_id, job_id = _doc_with_summarize_rows(4)
    summarize_document(job_id)

    with get_sessionmaker()() as session:
        summaries = session.scalars(select(Summary).where(Summary.document_id == doc_id)).all()
        # Rows 2 and 4 succeed, rows 1 and 3 fail transiently. WITH the reset the failures never
        # form a streak of two, so row 4 is never cancelled and both summaries persist. WITHOUT it
        # the streak reaches two at row 3, the remaining rows are cancelled, and row 4 is lost.
        assert {s.row_start for s in summaries} == {2, 4}


def test_giving_up_stops_submitting_the_remaining_rows(monkeypatch):
    """Giving up must stop WORK, not just relabel the outcome: the point is to spend three calls
    finding out the model is refusing, not a whole document's worth."""
    from google.genai import errors

    import app.services.summarize_engine as se
    from app.worker import tasks as tasks_mod

    calls = {"n": 0}

    def fake(pdf_path, row, model=None, prompt=None, standalone_studies=None, **_kw):
        calls["n"] += 1
        # A real refusal costs a round trip (~0.1s even when Vertex refuses at admission). Raising
        # INSTANTLY would let a one-worker pool run all twelve futures before the drain loop reads the
        # third result, so the test would measure the scheduler's head start rather than the give-up.
        time.sleep(0.02)
        raise errors.ClientError(429, {"error": {"code": 429, "message": "rate limited, retry"}})

    monkeypatch.setattr(se, "summarize_row", fake)
    monkeypatch.setattr(tasks_mod, "queue_for", lambda kind, user_id=None: _NoopQueue())
    monkeypatch.setattr(get_settings(), "summarize_pause_after", 99)
    monkeypatch.setattr(get_settings(), "summarize_giveup_after_failures", 3)
    monkeypatch.setattr(get_settings(), "pipeline_workers", 1)

    _doc_id, job_id = _doc_with_summarize_rows(12)
    summarize_document(job_id)

    # Not an exact count: a row can already be in flight when the third failure is drained, so the
    # bound is what matters - far fewer than the twelve a full pass would cost.
    assert 3 <= calls["n"] < 12


def test_giving_up_wins_over_pausing_at_the_default_thresholds(monkeypatch):
    """Both dials ship at 3, so a total refusal satisfies each at the same moment. Ending the job
    must win: pausing would auto-resume into the same wall, which IS the 96-minute failure."""
    from google.genai import errors

    import app.services.summarize_engine as se
    from app.worker import tasks as tasks_mod

    settings = get_settings()
    # State the premise rather than assume it: if a later change splits these defaults apart, this
    # test should say so instead of passing for the wrong reason.
    assert settings.summarize_pause_after == settings.summarize_giveup_after_failures == 3

    def fake(pdf_path, row, model=None, prompt=None, standalone_studies=None, **_kw):
        raise errors.ClientError(429, {"error": {"code": 429, "message": "rate limited, retry"}})

    monkeypatch.setattr(se, "summarize_row", fake)
    monkeypatch.setattr(tasks_mod, "queue_for", lambda kind, user_id=None: _NoopQueue())

    _doc_id, job_id = _doc_with_summarize_rows(8)
    summarize_document(job_id)

    with get_sessionmaker()() as session:
        assert session.get(Job, job_id).state == "needs_attention"


def test_a_success_still_running_when_the_pause_trips_is_not_thrown_away(monkeypatch):
    """The sibling of the give-up race, reachable IMMEDIATELY AFTER it.

    Once `giveup_candidate` is set the give-up guard can never fire again, and it continues without
    resetting `consecutive_transient` - which is already at the threshold, because both dials ship at
    3. So the very next transient failure lands in the pause branch, and that branch used to `break`,
    abandoning every row still RUNNING. A success among them was never read, `generated` stayed 0, the
    post-loop promotion fired, and `giveup_exc` is checked BEFORE `should_pause` - so a document where
    a row DID summarize ended as needs_attention instead of pausing and retrying the skipped rows.

    DETERMINISTIC BY CONSTRUCTION. Two earlier attempts were not, and each failed for its own reason
    worth recording:

    * a 0.4s sleep on the success passed on the unfixed code about half the time - the timing
      dependence this whole area exists to remove;
    * gating the success on the main thread's progress alone DEADLOCKED, because the give-up branch
      cancels every not-yet-STARTED row, so the second failing row was cancelled before it could run
      and the second failure never arrived.

    Hence the barrier: every row is held until all four are in flight, so `cancel()` can reach none of
    them. The failures then raise immediately, and the success is released only once the main thread
    has processed two of them - it calls `reason_for` once per failure, before either the give-up or
    the pause check. So the success is in flight at exactly the decision point and never read before
    it. Whether it is read AT ALL is precisely what `break` versus `continue` decides.
    """
    import threading

    from google.genai import errors

    import app.services.summarize_engine as se
    from app.worker import tasks as tasks_mod

    monkeypatch.setattr(get_settings(), "summarize_giveup_after_failures", 1)
    monkeypatch.setattr(get_settings(), "summarize_pause_after", 1)
    monkeypatch.setattr(get_settings(), "pipeline_workers", 4)

    all_in_flight = threading.Barrier(4, timeout=10)
    decision_reached = threading.Event()  # the main thread has processed two failures
    real_reason_for = tasks_mod.reason_for
    seen = []

    def gated_reason_for(exc):
        seen.append(1)
        if len(seen) >= 2:
            decision_reached.set()
        return real_reason_for(exc)

    def fake(pdf_path, row, model=None, prompt=None, standalone_studies=None, **_kw):
        all_in_flight.wait()  # nothing is cancellable once every row holds a lane
        if row["start"] == 1:  # the one row that answers
            assert decision_reached.wait(timeout=10), "the two failures were never processed"
            return _ok_output(row)
        raise errors.ClientError(429, {"error": {"code": 429, "message": "rate limited, retry"}})

    monkeypatch.setattr(tasks_mod, "reason_for", gated_reason_for)
    monkeypatch.setattr(se, "summarize_row", fake)
    monkeypatch.setattr(tasks_mod, "queue_for", lambda kind, user_id=None: _NoopQueue())

    _doc_id, job_id = _doc_with_summarize_rows(4)
    summarize_document(job_id)

    with get_sessionmaker()() as session:
        job = session.get(Job, job_id)
        assert job.state == "paused", (
            "a row summarized, so the job must pause and retry the rest rather than end - "
            f"got {job.state!r}"
        )
        stored = session.query(Summary).filter(Summary.document_id == _doc_id).all()
        assert len(stored) == 1, (
            f"the successful row must be committed, not discarded; stored {len(stored)}"
        )


def test_summarize_needs_attention_on_permanent_keeps_partial(monkeypatch):
    """A permanent per-row failure (empty OCR) ends the job 'needs_attention' naming the row,
    while every readable row is still persisted."""
    import app.services.summarize_engine as se

    def fake(pdf_path, row, model=None, prompt=None, standalone_studies=None, **_kw):
        if int(row["start"]) == 1:
            raise EmptyExtractionError("no OCR text for pages 1-1")
        return _ok_output(row)

    monkeypatch.setattr(se, "summarize_row", fake)

    doc_id, job_id = _doc_with_summarize_rows(2)
    summarize_document(job_id)

    with get_sessionmaker()() as session:
        job = session.get(Job, job_id)
        assert job.state == "needs_attention"
        assert session.get(Document, doc_id).status == "needs_attention"
        assert "could not be summarized" in (job.error or "")
        assert job.attention
        assert job.attention["rows"][0]["pages"] == "1-1"
        summaries = session.scalars(select(Summary).where(Summary.document_id == doc_id)).all()
        # readable row kept
        assert len(summaries) == 1
        assert summaries[0].row_start == 2


def test_job_progress_exposes_attention_rows(monkeypatch):
    """H1: the status payload (Job.progress) surfaces the per-row failure detail so the UI can list
    + highlight exactly which sub-documents failed, with the reason. (Worker persistence itself is
    covered by test_summarize_needs_attention_on_permanent_keeps_partial.)"""
    import app.services.summarize_engine as se

    def fake(pdf_path, row, model=None, prompt=None, standalone_studies=None, **_kw):
        if int(row["start"]) == 1:
            raise EmptyExtractionError("no OCR text for pages 1-1")
        return _ok_output(row)

    monkeypatch.setattr(se, "summarize_row", fake)

    doc_id, job_id = _doc_with_summarize_rows(2)
    summarize_document(job_id)

    with get_sessionmaker()() as session:
        progress = session.get(Job, job_id).progress()
        assert progress["state"] == "needs_attention"
        assert progress["attention"]["rows"][0]["pages"] == "1-1"
        assert "readable text" in progress["attention"]["rows"][0]["reason"].lower()


def test_summarize_pauses_when_pool_times_out(monkeypatch):
    """A stalled summarize pool (rows neither succeed nor error within pool_timeout) pauses +
    schedules a resume rather than hanging; the outstanding rows retry on the next run."""
    import time

    import app.services.summarize_engine as se
    from app.worker import tasks as tasks_mod

    monkeypatch.setattr(
        se,
        "summarize_row",
        lambda pdf_path, row, model=None, prompt=None, standalone_studies=None, **_kw: time.sleep(
            1.5
        ),
    )

    scheduled: dict = {}

    class _FakeQueue:
        def enqueue_in(self, td, fn, arg, job_timeout=None, on_stopped=None, on_failure=None):
            scheduled["arg"] = arg
            return type("_J", (), {"id": "rq-resume-timeout"})()

    monkeypatch.setattr(tasks_mod, "queue_for", lambda kind, user_id=None: _FakeQueue())
    settings = get_settings()  # shrink the size-aware pool budget to ~1s
    monkeypatch.setattr(settings, "job_timeout", 1)
    monkeypatch.setattr(settings, "job_timeout_per_page", 0.0)
    monkeypatch.setattr(settings, "future_timeout_margin_seconds", 0)

    doc_id, job_id = _doc_with_summarize_rows(2)
    summarize_document(job_id)

    with get_sessionmaker()() as session:
        job = session.get(Job, job_id)
        assert job.state == "paused"
        assert job.rq_job_id == "rq-resume-timeout"
        assert session.get(Document, doc_id).status == "summarizing"
    assert str(scheduled["arg"]) == str(job_id)


def test_second_job_conflicts_while_paused(monkeypatch):
    """A paused summarize job is in-flight: a second job for the same document must 409."""
    doc_id, job_id = _doc_with_summarize_rows(1)
    with get_sessionmaker()() as session:
        session.get(Job, job_id).state = "paused"
        session.commit()
    with get_sessionmaker()() as session, pytest.raises(jobs.JobConflict):
        jobs.create_job(session, doc_id, "summarize", model="m", prompt_version="1")


def test_classify_document_classifies_the_rows_aggregate_actually_seeds(monkeypatch):
    """WHEN a combined upload is classified, THE SYSTEM SHALL classify rows that arrive UNCHECKED.

    `aggregate_documents` - the only producer of rows for a classify job - seeds every row at category
    100 with `include=summarize_default_for(session, "100")`, and 100 is the one category that is off
    by default. So every row arrives `include=False`.

    #84 scoped the duplicate check to the rows chosen for summary and the same `include.is_(True)`
    predicate landed on this query, which then selected NOTHING: a combined upload was never
    categorized, every sub-record stayed in General unchecked, and the job still reported done because
    its total was 0. The contract is stated on the seeding line itself - "category 100 (General) seeds
    to unchecked; classify_document re-derives per row" - and the loop reassigns `row.include` from the
    category it decides, so filtering on the value this function exists to REPLACE was the defect.

    `test_classify_document_sets_each_rows_category` hand-seeds `include=True`, which is why the suite
    never exercised the real input.
    """
    import app.services.classification as classification
    from app.services.classification import Classification
    from app.worker.tasks import classify_document

    # Classify to Treating reports (1), which IS on by default, so a correctly-processed row flips
    # include False -> True. That makes the assertion unambiguous: neither value can survive by luck.
    monkeypatch.setattr(
        classification,
        "classify",
        lambda title, page_text=None: Classification("1", "high", "rules", needs_review=False),
    )
    doc_id = _make_user_and_doc(page_count=2)
    with get_sessionmaker()() as session:
        seeded_include = catalog.summarize_default_for(session, "100")
        assert seeded_include is False, "premise: General is the off-by-default category"
        for idx in range(2):
            session.add(
                ReviewRow(
                    document_id=doc_id,
                    idx=idx,
                    start=idx + 1,
                    end=idx + 1,
                    category="100",
                    title="-",
                    date="-",
                    injury_date="-",
                    flag="-",
                    include=seeded_include,  # exactly what aggregate_documents writes
                )
            )
        session.commit()
        job_id = jobs.create_job(session, doc_id, "classify", model="m", prompt_version="1").id

    classify_document(job_id)
    with get_sessionmaker()() as session:
        assert session.get(Job, job_id).state == "done"
        rows = session.scalars(
            select(ReviewRow).where(ReviewRow.document_id == doc_id).order_by(ReviewRow.idx)
        ).all()
        assert [r.category for r in rows] == ["1", "1"], (
            "rows seeded unchecked were never classified, so a combined upload stays in General"
        )
        assert all(r.include is True for r in rows), (
            "include must be re-derived from the new category"
        )


def test_classify_document_sets_each_rows_category(monkeypatch):
    """P6: classify_document classifies each seeded row (classifier mocked) - no always-category_01."""
    import app.services.classification as classification
    from app.services.classification import Classification
    from app.worker.tasks import classify_document

    # Classify to Depositions (9), which is off-by-default, so include must flip to False.
    monkeypatch.setattr(
        classification,
        "classify",
        lambda title, page_text=None: Classification("100", "high", "rules", needs_review=False),
    )
    doc_id = _make_user_and_doc(page_count=2)
    with get_sessionmaker()() as session:
        for idx in range(2):
            session.add(
                ReviewRow(
                    document_id=doc_id,
                    idx=idx,
                    start=idx + 1,
                    end=idx + 1,
                    category="100",
                    title="-",
                    date="-",
                    injury_date="-",
                    flag="-",
                    include=True,
                )
            )
        session.commit()
        job_id = jobs.create_job(session, doc_id, "classify", model="m", prompt_version="1").id

    classify_document(job_id)
    with get_sessionmaker()() as session:
        assert session.get(Job, job_id).state == "done"
        rows = session.scalars(
            select(ReviewRow).where(ReviewRow.document_id == doc_id).order_by(ReviewRow.idx)
        ).all()
        assert [r.category for r in rows] == ["100", "100"]  # per-row classification applied
        # include RE-DERIVED from the new category, which is the point: the rows were seeded
        # include=True and General (100) is off-by-default, so a False here can only come from
        # re-derivation. Was Depositions (9) until it became on-by-default on 2026-08-06.
        assert all(r.include is False for r in rows)


def _fake_row_text(texts, fail_on=()):
    """Stand-in for page_text.get_row_text_with_report, keyed on a row's first page.

    Dedup reads row text from the page store now rather than OCRing it directly, so the seam these
    tests stub moved. Same (text, report) contract, because that contract is exactly what dedup
    depends on: an errored page and a blank page mean different things to a reviewer.
    """

    def fake(session, document_id, pages, pdf_path=None, **kwargs):
        pages = list(pages)
        first = pages[0]
        if first in fail_on:
            raise RuntimeError("ocr boom")
        text = texts.get(first, "")
        blank = [] if text.strip() else list(pages)
        return text, {"pages": list(pages), "errored": [], "blank": blank}

    return fake


def _fake_ocr(texts, fail_on=()):
    """Stand-in for ocr.extract_pages_with_report keyed on a row's first page.

    Returns the (text, report) pair the real helper does; a page in ``fail_on`` raises, and a page
    absent from ``texts`` reads blank - the two outcomes dedup now has to tell apart.
    """

    def fake(path, pages, **kwargs):
        first = pages[0]
        if first in fail_on:
            raise RuntimeError("ocr boom")
        text = texts.get(first, "")
        blank = [] if text.strip() else list(pages)
        return text, {"pages": len(pages), "errored": [], "blank": blank}

    return fake


def test_dedup_document_clusters_confirmed_duplicates(monkeypatch):
    """dedup_document OCRs each row once, clusters near-identical text, and stores a shared
    dupe_group for the confirmed copies (OCR + confirm are mocked; cluster_rows runs for real)."""
    doc_id = _make_user_and_doc(page_count=3)
    with get_sessionmaker()() as session:
        for idx, (start, end) in enumerate([(1, 1), (2, 2), (3, 3)]):
            session.add(
                ReviewRow(
                    document_id=doc_id,
                    idx=idx,
                    start=start,
                    end=end,
                    category="1",
                    title="T",
                    date="-",
                    injury_date="-",
                    flag="-",
                    include=True,
                )
            )
        session.commit()
        job_id = jobs.create_job(session, doc_id, "dedup", model="m", prompt_version="1").id

    # Pages 1 and 2 are the same document; page 3 is distinct.
    texts = {
        1: "alpha beta gamma delta epsilon zeta eta theta",
        2: "alpha beta gamma delta epsilon zeta eta theta",
        3: "completely different words nothing shared at all here",
    }
    monkeypatch.setattr("app.services.page_text.get_row_text_with_report", _fake_row_text(texts))
    # Trust the algorithmic candidate (no Vertex call in the test).
    monkeypatch.setattr("app.services.dedup.confirm_cluster", lambda members, model=None: members)

    dedup_document(job_id)

    with get_sessionmaker()() as session:
        assert session.get(Job, job_id).state == "done"
        rows = {
            r.idx: r
            for r in session.scalars(
                select(ReviewRow).where(ReviewRow.document_id == doc_id).order_by(ReviewRow.idx)
            ).all()
        }
    # OCR text persisted per row
    assert rows[0].source_text
    assert rows[1].source_text
    assert rows[0].dupe_group is not None
    assert rows[0].dupe_group == rows[1].dupe_group  # the two copies share a group
    assert rows[2].dupe_group is None  # the distinct document is not grouped


def test_dedup_document_skips_ocred_rows_and_survives_an_ocr_failure(monkeypatch):
    """dedup_document reuses stored source_text (no re-OCR) and tolerates a per-row OCR failure.

    The confirm step no longer decides this case: at similarity 1.0 the text has already answered the
    question, so the cluster is kept without a model call (see the model-override test below).
    """
    doc_id = _make_user_and_doc(page_count=3)
    with get_sessionmaker()() as session:
        # row0 already has OCR text (should be skipped); row1's page will fail OCR; row2 is normal
        # and shares row0's text so they form a candidate cluster.
        session.add(
            ReviewRow(
                document_id=doc_id,
                idx=0,
                start=1,
                end=1,
                category="1",
                title="T",
                date="-",
                injury_date="-",
                flag="-",
                include=True,
                source_text="alpha beta gamma delta epsilon",
            )
        )
        for idx, (start, end) in ((1, (2, 2)), (2, (3, 3))):
            session.add(
                ReviewRow(
                    document_id=doc_id,
                    idx=idx,
                    start=start,
                    end=end,
                    category="1",
                    title="T",
                    date="-",
                    injury_date="-",
                    flag="-",
                    include=True,
                )
            )
        session.commit()
        job_id = jobs.create_job(session, doc_id, "dedup", model="m", prompt_version="1").id

    ocr_calls = []
    same = "alpha beta gamma delta epsilon"

    def fake_row_text(session, document_id, pages, pdf_path=None, **kwargs):
        pages = list(pages)
        ocr_calls.append(pages[0])
        if pages[0] == 2:
            raise RuntimeError("ocr boom")  # row1: per-row OCR failure is tolerated
        return same, {"pages": pages, "errored": [], "blank": []}

    # Dedup reads row text from the page store now, so that is the seam to stub.
    monkeypatch.setattr("app.services.page_text.get_row_text_with_report", fake_row_text)
    confirm_calls = []
    monkeypatch.setattr(
        "app.services.dedup.confirm_cluster",
        lambda members, model=None: confirm_calls.append(members) or members,
    )

    dedup_document(job_id)

    with get_sessionmaker()() as session:
        assert session.get(Job, job_id).state == "done"
        rows = {
            r.idx: r
            for r in session.scalars(select(ReviewRow).where(ReviewRow.document_id == doc_id)).all()
        }
    assert 1 not in ocr_calls  # row0 already had source_text -> its page was not re-OCR'd
    assert rows[0].source_text == same  # unchanged
    assert rows[1].source_text == ""  # OCR failed -> empty, run still completed
    # row1 has no text, so it cannot match anything; rows 0 and 2 are identical and cluster.
    assert rows[1].dupe_group is None
    assert rows[0].dupe_group == rows[2].dupe_group is not None
    assert confirm_calls == []  # similarity 1.0 settled it without spending a Vertex call


def test_dedup_document_rejects_a_form_series_before_spending_a_confirm_call(monkeypatch):
    """WHEN candidate members share neither a date nor a title and their content is not near-identical,
    THE SYSTEM SHALL drop the candidate WITHOUT calling the model.

    This is the dominant false positive on real records: a recurring form whose members span many
    dates. Gating before the call improves precision and removes a Vertex call per rejected cluster.
    """
    doc_id = _make_user_and_doc(page_count=2)
    shared = "a1 b2 c3 d4 e5 f6 g7 h8 i9 j0"
    job_id = _dedup_rows(
        doc_id,
        [
            (1, 1, True, False, None, f"{shared} {'x' * 40}"),
            (2, 2, True, False, None, f"{shared} {'y' * 40}"),
        ],
        dates=["05/08/2022", "06/12/2022"],  # different visits
        titles=["Work Status Report", "Progress Note"],  # and different documents
    )
    confirm_calls = []
    monkeypatch.setattr(
        "app.services.dedup.confirm_cluster",
        lambda members, model=None: confirm_calls.append(members) or members,
    )

    dedup_document(job_id)

    rows = _rows_by_idx(doc_id)
    assert all(r.dupe_group is None for r in rows.values())
    assert confirm_calls == []  # rejected by metadata, so no quota was spent on it


def test_dedup_document_still_honours_a_confirm_rejection_below_the_override(monkeypatch):
    """The model keeps its say on the ambiguous cluster: same date AND title (so the accuracy gate
    passes on metadata) but middling content similarity, which is exactly where a form filled out
    twice on one day is indistinguishable from a re-scan without reading it."""
    doc_id = _make_user_and_doc(page_count=2)
    shared = "a1 b2 c3 d4 e5 f6 g7 h8 i9 j0"
    job_id = _dedup_rows(
        doc_id,
        [
            (1, 1, True, False, None, f"{shared} {'x' * 40}"),
            (2, 2, True, False, None, f"{shared} {'y' * 40}"),
        ],
        dates=["05/08/2022", "05/08/2022"],
        titles=["Work Status Report", "Work Status Report"],
    )
    confirm_calls = []
    monkeypatch.setattr(
        "app.services.dedup.confirm_cluster",
        lambda members, model=None: confirm_calls.append(members) or [],
    )

    dedup_document(job_id)

    rows = _rows_by_idx(doc_id)
    assert len(confirm_calls) == 1  # the gate let it through to the model
    assert all(r.dupe_group is None for r in rows.values())  # and the model's rejection stands


def _visit_series_with_a_faxed_copy(doc_id):
    """A therapy form at three visits plus a re-faxed copy of the third (rows 2 and 3).

    The form's header fills the first 1,500 characters at every visit, so the visits chain across
    dates on content; the fax line shifts the copy's excerpt, so it joins its original on the date
    alone. That chain is rejected whole - the shape a reviewer reported on 2026-10-29.
    """
    header = " ".join(
        f"clinic{i % 7} therapy services daily note form patient field{i} diagnosis code{i}"
        for i in range(24)
    )
    fax = " ".join(
        f"fax transmission from sender{i} to receiver{i} page {i} of seven" for i in range(5)
    )

    def visit(n):
        return f"{header} subjective complaints for visit {n} pain level {n} plan minutes {n * 7}"

    return _dedup_rows(
        doc_id,
        [
            (1, 2, True, False, None, visit(11)),
            (3, 4, True, False, None, visit(22)),
            (5, 6, True, False, None, visit(33)),
            (7, 8, True, False, None, f"{fax} {visit(33)}"),
        ],
        dates=["08/13/2025", "08/20/2025", "08/27/2025", "08/27/2025"],
        titles=["Daily Note"] * 4,
    )


def test_dedup_document_finds_a_copy_inside_a_visit_series(monkeypatch, caplog):
    """WHEN two copies of one visit's note sit in a series of visits, THE SYSTEM SHALL put the
    copies to the confirm call and group them.

    The reviewer's report end to end: the whole chain used to be rejected without a model call and
    the copies were never shown. The chain itself cannot form any more - two known dates that
    differ never pair (2026-12-18) - so the copies now reach the model as a candidate of their own
    rather than as a recovered part."""
    doc_id = _make_user_and_doc(page_count=8)
    job_id = _visit_series_with_a_faxed_copy(doc_id)
    asked = []
    monkeypatch.setattr(
        "app.services.dedup.confirm_cluster",
        lambda members, model=None: asked.append(len(members)) or members,
    )

    with caplog.at_level("INFO", logger="app.worker.tasks"):
        dedup_document(job_id)

    rows = _rows_by_idx(doc_id)
    assert rows[2].dupe_group is not None
    assert rows[2].dupe_group == rows[3].dupe_group
    assert rows[0].dupe_group is None
    assert rows[1].dupe_group is None
    assert asked == [2]  # one call, and only the two copies reached the model


def test_dedup_document_still_lets_the_model_refuse_a_recovered_copy(monkeypatch):
    """GUARD: a recovered part is a candidate like any other - the model's "distinct" stands."""
    doc_id = _make_user_and_doc(page_count=8)
    job_id = _visit_series_with_a_faxed_copy(doc_id)
    monkeypatch.setattr("app.services.dedup.confirm_cluster", lambda members, model=None: [])

    dedup_document(job_id)

    assert all(r.dupe_group is None for r in _rows_by_idx(doc_id).values())


def test_dedup_document_counts_rows_it_could_not_read(monkeypatch):
    """WHEN a row's pages yield no text, THE SYSTEM SHALL leave it ungrouped and record that it was
    never compared - empty text scores 0.0 against everything, so such a row is invisible to the
    check rather than merely unmatched (measured live at 18 of 91 rows)."""
    doc_id = _make_user_and_doc(page_count=3)
    same = "alpha beta gamma delta epsilon zeta eta theta"
    job_id = _dedup_rows(
        doc_id,
        [
            (1, 1, True, False, None, None),
            (2, 2, True, False, None, None),
            (3, 3, True, False, None, None),
        ],
    )
    # Page 3 reads clean but carries no words (a film or separator sheet).
    monkeypatch.setattr(
        "app.services.page_text.get_row_text_with_report", _fake_row_text({1: same, 2: same})
    )
    monkeypatch.setattr("app.services.dedup.confirm_cluster", lambda members, model=None: members)

    dedup_document(job_id)

    rows = _rows_by_idx(doc_id)
    assert rows[0].dupe_group == rows[1].dupe_group is not None
    assert rows[2].source_text == ""  # persisted as read-and-empty, not left NULL
    assert rows[2].dupe_group is None


def _dedup_rows(doc_id, specs, dates=None, titles=None, kept=()):
    """Seed ReviewRows from (start, end, include, dismissed, group, text) tuples + a dedup job id.

    ``dates`` / ``titles`` override the per-row metadata, which the accuracy gate reads: the default
    "-" date is UNKNOWN and never matches, so a default-seeded cluster is judged on content alone.
    ``kept`` lists the row indexes a reviewer kept (`dupe_primary`).
    """
    with get_sessionmaker()() as session:
        for idx, (start, end, include, dismissed, group, text) in enumerate(specs):
            session.add(
                ReviewRow(
                    document_id=doc_id,
                    idx=idx,
                    start=start,
                    end=end,
                    category="1",
                    title=titles[idx] if titles else "T",
                    date=dates[idx] if dates else "-",
                    injury_date="-",
                    flag="-",
                    include=include,
                    dupe_dismissed=dismissed,
                    dupe_primary=idx in kept,
                    dupe_group=group,
                    source_text=text,
                )
            )
        session.commit()
        return jobs.create_job(session, doc_id, "dedup", model="m", prompt_version="1").id


def _rows_by_idx(doc_id):
    with get_sessionmaker()() as session:
        return {
            r.idx: r
            for r in session.scalars(
                select(ReviewRow).where(ReviewRow.document_id == doc_id).order_by(ReviewRow.idx)
            ).all()
        }


def test_dedup_document_skips_excluded_rows_and_asks_a_dismissed_pair_again(monkeypatch):
    """Scope is the rows the reviewer CHECKED - an excluded copy is not read and not clustered - and a
    re-check asks again about a pair the reviewer dismissed, even with the same copies: every group
    a run finds is a new question (the senior reviewer, 2026-12-16). Until that date a dismissal
    of the same copies was re-applied, so old answers sat among new pairs.

    Inverted on 2026-08-06. Dedup used to cover every row, on the reasoning that General and
    Depositions are unchecked by default and that is where re-scanned letters live. Depositions became
    checked by default (PR #82), and the residual General gap was accepted: a row the reviewer
    excluded will not be summarized, so a duplicate among excluded rows cannot reach a client."""
    doc_id = _make_user_and_doc(page_count=5)
    same = "alpha beta gamma delta epsilon zeta eta theta"
    dismissed_text = "kappa lambda mu nu xi omicron pi rho sigma"
    job_id = _dedup_rows(
        doc_id,
        [
            (1, 1, True, False, None, None),
            (2, 2, False, False, None, None),  # excluded copy of page 1
            (3, 3, True, True, 7, dismissed_text),  # dismissed pair, member A
            (4, 4, True, True, 7, dismissed_text),  # dismissed pair, member B
            (5, 5, True, False, None, None),  # distinct
        ],
    )
    texts = {1: same, 2: same, 5: "completely different words nothing shared at all here"}
    monkeypatch.setattr("app.services.page_text.get_row_text_with_report", _fake_row_text(texts))
    monkeypatch.setattr("app.services.dedup.confirm_cluster", lambda members, model=None: members)

    dedup_document(job_id)

    rows = _rows_by_idx(doc_id)
    # The excluded copy is left entirely alone: not clustered, and not even OCR'd - its source_text
    # stays None, which is what proves the row was skipped rather than read and found unique.
    assert rows[1].include is False
    assert rows[1].dupe_group is None
    assert rows[1].source_text is None
    # Its included twin therefore has nothing to pair with and is not a duplicate either.
    assert rows[0].dupe_group is None
    assert rows[0].dupe_dismissed is False
    # The dismissed pair was re-examined and comes back with no answer (same two page ranges).
    assert rows[2].dupe_group == rows[3].dupe_group is not None
    assert rows[2].dupe_dismissed is False
    assert rows[3].dupe_dismissed is False
    assert rows[4].dupe_group is None
    # Nothing survives a re-check now, so group ids restart from 1 rather than climbing forever.
    assert min(r.dupe_group for r in rows.values() if r.dupe_group) == 1


def test_dedup_document_resurfaces_a_dismissed_cluster_that_gained_a_copy(monkeypatch):
    """WHEN a dismissed cluster gains a copy, the reviewer's earlier "not duplicates" answered a
    different question, so the new cluster must come back for review."""
    doc_id = _make_user_and_doc(page_count=3)
    same = "kappa lambda mu nu xi omicron pi rho sigma"
    job_id = _dedup_rows(
        doc_id,
        [
            (1, 1, True, True, 4, same),  # previously dismissed as a PAIR
            (2, 2, True, True, 4, same),
            (3, 3, True, False, None, same),  # a third copy has appeared since
        ],
    )
    monkeypatch.setattr("app.services.dedup.confirm_cluster", lambda members, model=None: members)

    dedup_document(job_id)

    rows = _rows_by_idx(doc_id)
    assert rows[0].dupe_group == rows[1].dupe_group == rows[2].dupe_group is not None
    assert [rows[i].dupe_dismissed for i in (0, 1, 2)] == [False, False, False]


def _cluster(rows, idxs):
    """The duplicates tab's reading of one group, as `_cluster_needs_review` sees it."""
    from app.api.documents import _cluster_needs_review

    return _cluster_needs_review([rows[i] for i in idxs])


def test_a_recheck_shows_a_kept_copy_in_a_new_group_without_its_kept_mark(monkeypatch):
    """DEMONSTRATES the senior reviewer's report (2026-12-16). A copy kept in an earlier check joins
    a NEW group on a re-check; its old "kept" used to ride along, so the tab showed a pair nobody
    had answered as half answered ("Kept" beside "Also keep"). Now the new group starts with no
    answer.

    The copy that earlier answer left out stays left out: the run reads only ticked rows and never
    changes `include`, so a settled keep is not undone - only its mark on the tab goes."""
    doc_id = _make_user_and_doc(page_count=3)
    same = "alpha beta gamma delta epsilon zeta eta theta"
    job_id = _dedup_rows(
        doc_id,
        [
            (1, 1, True, False, 2, same),  # kept in an earlier check
            (2, 2, False, False, 2, same),  # the copy that keep left out
            (3, 3, True, False, None, same),  # a new copy, found by this check
        ],
        kept=(0,),
    )
    monkeypatch.setattr("app.services.dedup.confirm_cluster", lambda members, model=None: members)

    dedup_document(job_id)

    rows = _rows_by_idx(doc_id)
    assert rows[0].dupe_group == rows[2].dupe_group is not None
    assert rows[0].dupe_primary is False
    assert rows[2].dupe_primary is False
    assert _cluster(rows, (0, 2)) is True
    # The copy left out earlier stays out and is no longer shown in any group.
    assert rows[1].include is False
    assert rows[1].dupe_group is None
    assert rows[1].dupe_primary is False


def test_a_recheck_asks_again_about_a_pair_whose_copies_were_both_kept(monkeypatch):
    """DEMONSTRATES the second card of the report: two ticked copies that both carry an old
    "kept" (each kept in an earlier group, or one kept and one "also kept") are grouped again.
    With the marks carried, the tab called the pair "Resolved" before the reviewer had looked at
    it (22 groups on the live box). Now it reads "Needs review"."""
    doc_id = _make_user_and_doc(page_count=2)
    same = "alpha beta gamma delta epsilon zeta eta theta"
    job_id = _dedup_rows(
        doc_id,
        [(1, 1, True, False, 4, same), (2, 2, True, False, 9, same)],
        kept=(0, 1),
    )
    monkeypatch.setattr("app.services.dedup.confirm_cluster", lambda members, model=None: members)

    dedup_document(job_id)

    rows = _rows_by_idx(doc_id)
    assert rows[0].dupe_group == rows[1].dupe_group is not None
    assert [rows[0].dupe_primary, rows[1].dupe_primary] == [False, False]
    assert rows[0].include is True
    assert rows[1].include is True
    assert _cluster(rows, (0, 1)) is True


def test_a_recheck_clears_a_kept_mark_on_a_row_that_joins_no_group(monkeypatch):
    """A kept mark is cleared on every row of the record, not only on the rows grouped again: a mark
    left on a row that joins no group this time would reappear on the next group it joins."""
    doc_id = _make_user_and_doc(page_count=2)
    job_id = _dedup_rows(
        doc_id,
        [
            (1, 1, True, False, 3, "alpha beta gamma delta epsilon zeta eta theta"),
            (2, 2, True, False, None, "completely different words nothing shared at all here"),
        ],
        kept=(0,),
    )
    monkeypatch.setattr("app.services.dedup.confirm_cluster", lambda members, model=None: members)

    dedup_document(job_id)

    rows = _rows_by_idx(doc_id)
    assert rows[0].dupe_group is None
    assert rows[0].dupe_primary is False
    assert rows[0].include is True


def test_a_failed_recheck_keeps_the_answers_already_given(monkeypatch):
    """GUARD: the answers go only with a COMPLETED run. A run that dies keeps the last check's
    groups and the reviewer's answers on them, so nothing already decided is lost to a failed
    re-check."""
    doc_id = _make_user_and_doc(page_count=4)
    same = "alpha beta gamma delta epsilon zeta eta theta"
    job_id = _dedup_rows(
        doc_id,
        [
            (1, 1, True, False, 1, same),
            (2, 2, False, False, 1, same),
            (3, 3, True, True, 2, same),
            (4, 4, True, True, 2, same),
        ],
        kept=(0,),
    )

    def boom(*a, **k):
        raise RuntimeError("clustering blew up")

    monkeypatch.setattr("app.services.dedup.cluster_rows", boom)

    dedup_document(job_id)

    rows = _rows_by_idx(doc_id)
    assert [rows[i].dupe_group for i in range(4)] == [1, 1, 2, 2]
    assert [rows[i].dupe_primary for i in range(4)] == [True, False, False, False]
    assert [rows[i].dupe_dismissed for i in range(4)] == [False, False, True, True]


def test_dedup_document_failure_leaves_the_previous_clusters_intact(monkeypatch):
    """WHEN a dedup run dies before it finishes, the clusters already on the tab SHALL survive -
    clearing them mid-run used to leave the reviewer looking at "No duplicates"."""
    doc_id = _make_user_and_doc(page_count=2)
    same = "alpha beta gamma delta epsilon zeta eta theta"
    job_id = _dedup_rows(
        doc_id,
        [(1, 1, True, False, 3, same), (2, 2, True, False, 3, same)],
    )

    def boom(*a, **k):
        raise RuntimeError("clustering blew up")

    monkeypatch.setattr("app.services.dedup.cluster_rows", boom)

    dedup_document(job_id)

    with get_sessionmaker()() as session:
        assert session.get(Job, job_id).state == "error"
    rows = _rows_by_idx(doc_id)
    assert rows[0].dupe_group == rows[1].dupe_group == 3  # untouched
    assert rows[0].source_text
    assert rows[1].source_text


def test_dedup_document_stores_the_cluster_similarity(monkeypatch):
    """The score the clusterer computes is persisted on every member, so the API can report WHY rows
    clustered: near-identical copies score ~1.0."""
    doc_id = _make_user_and_doc(page_count=3)
    same = "alpha beta gamma delta epsilon zeta eta theta"
    job_id = _dedup_rows(
        doc_id,
        [
            (1, 1, True, False, None, same),
            (2, 2, True, False, None, same),
            (3, 3, True, False, None, "completely different words nothing shared at all"),
        ],
    )
    monkeypatch.setattr("app.services.dedup.confirm_cluster", lambda members, model=None: members)

    dedup_document(job_id)

    rows = _rows_by_idx(doc_id)
    assert rows[0].dupe_similarity == rows[1].dupe_similarity == 1.0
    assert rows[2].dupe_similarity is None  # a singleton carries no cluster score


def test_the_similarity_override_skips_the_confirm_call_rather_than_passing_it(monkeypatch):
    """WHEN a candidate scores at or above dupe_model_override, THE SYSTEM SHALL group it WITHOUT
    asking the model.

    No existing test can tell "the confirm call was skipped" from "the confirm call was made and
    agreed". Several patch `confirm_cluster` and then assert a grouping the override produced without
    ever consulting the patch - test_dedup_document_stores_the_cluster_similarity above is one - so
    they read as protecting the confirm path while asserting nothing about it.

    This spy REFUSES everything it is asked. If the override stops firing, the candidate goes to the
    model, comes back rejected, and the rows arrive ungrouped.
    """
    doc_id = _make_user_and_doc(page_count=2)
    same = "alpha beta gamma delta epsilon zeta eta theta"
    job_id = _dedup_rows(doc_id, [(1, 1, True, False, None, same), (2, 2, True, False, None, same)])

    asked = []

    def refuse_everything(members, model=None):
        asked.append(members)
        return []

    monkeypatch.setattr("app.services.dedup.confirm_cluster", refuse_everything)

    dedup_document(job_id)

    assert asked == [], "identical text is above the override, so the model must not be asked"
    rows = _rows_by_idx(doc_id)
    assert rows[0].dupe_group is not None
    assert rows[0].dupe_group == rows[1].dupe_group
    assert rows[0].dupe_similarity == 1.0


def _refusing_spy(asked):
    def refuse_everything(members, model=None):
        asked.append(members)
        return []

    return refuse_everything


def test_two_different_known_dates_are_never_put_to_the_model(monkeypatch):
    """WHEN two rows carry different known dates, THE SYSTEM SHALL NOT offer them as duplicates,
    however alike their text - the senior reviewer, 2026-12-17. Byte-identical rows here, so
    nothing but the dates keeps them apart."""
    doc_id = _make_user_and_doc(page_count=2)
    same = "alpha beta gamma delta epsilon zeta eta theta"
    job_id = _dedup_rows(
        doc_id,
        [(1, 1, True, False, None, same), (2, 2, True, False, None, same)],
        dates=["05/08/2022", "06/12/2022"],
    )
    asked = []
    monkeypatch.setattr("app.services.dedup.confirm_cluster", _refusing_spy(asked))

    dedup_document(job_id)

    assert asked == [], "different dates: no candidate, so no call"
    rows = _rows_by_idx(doc_id)
    assert rows[0].dupe_group is None
    assert rows[1].dupe_group is None


def test_a_copy_the_pipeline_could_not_date_is_still_grouped(monkeypatch):
    # Guard: an unknown date is not a second date, so content still settles it and a re-scan the
    # pipeline could not date is found.
    doc_id = _make_user_and_doc(page_count=2)
    same = "alpha beta gamma delta epsilon zeta eta theta"
    job_id = _dedup_rows(
        doc_id,
        [(1, 1, True, False, None, same), (2, 2, True, False, None, same)],
        dates=["05/08/2022", "-"],
    )
    monkeypatch.setattr("app.services.dedup.confirm_cluster", lambda members, model=None: members)

    dedup_document(job_id)

    rows = _rows_by_idx(doc_id)
    assert rows[0].dupe_group is not None
    assert rows[0].dupe_group == rows[1].dupe_group


def test_one_known_date_and_one_unknown_still_skips_the_call(monkeypatch):
    # Guard: an unknown date is not a second date, so the override still settles it.
    doc_id = _make_user_and_doc(page_count=2)
    same = "alpha beta gamma delta epsilon zeta eta theta"
    job_id = _dedup_rows(
        doc_id,
        [(1, 1, True, False, None, same), (2, 2, True, False, None, same)],
        dates=["05/08/2022", "-"],
    )
    asked = []
    monkeypatch.setattr("app.services.dedup.confirm_cluster", _refusing_spy(asked))

    dedup_document(job_id)

    assert asked == []
    rows = _rows_by_idx(doc_id)
    assert rows[0].dupe_group is not None
    assert rows[0].dupe_group == rows[1].dupe_group


def test_each_rows_text_is_committed_before_the_next_row_is_read(monkeypatch):
    """WHEN a row's text has been read, THE SYSTEM SHALL commit it before reading the next row.

    The per-row commit inside the OCR loop is what makes a run that dies halfway cheap to retry: the
    pages already read stay read. It is the OPPOSITE policy to the end-of-run grouping rewrite, which
    is deliberately atomic, and the two live in the same function - so an extraction that lifted the
    commit out of the loop, or pushed the final one into a helper, would swap them.

    Observed from a SEPARATE session opened INSIDE the OCR stub, which is the only point where the
    per-row commit is the thing that did the work. Two earlier versions of this test were inert and
    were caught by deleting the commit and watching them still pass:

    - Asserting after the run: the failure path commits the job's error state on the same session and
      flushes the pending source_text with it.
    - Probing from inside the clustering stub: `report(stage, total, total)` runs just before it, and
      the completion tick is exempt from the throttle at `_run`, so it always commits.

    The intervening per-row `report("deduping", i, total)` IS throttled (same stage, current < total,
    inside the interval), so between two rows nothing else commits - which is what makes this the
    right seam.

    test_dedup_document_failure_leaves_the_previous_clusters_intact is inert for a simpler reason:
    `_dedup_rows` SEEDS source_text, so its assertion holds on the fixture alone.
    """
    doc_id = _make_user_and_doc(page_count=2)
    job_id = _dedup_rows(doc_id, [(1, 1, True, False, None, ""), (2, 2, True, False, None, "")])
    texts = {1: "alpha beta gamma delta", 2: "epsilon zeta eta theta"}
    read_text = _fake_row_text(texts)
    seen = {}

    def probe_then_read(session, document_id, pages, pdf_path=None, **kwargs):
        pages = list(pages)
        with get_sessionmaker()() as probe:
            seen[pages[0]] = {
                row.idx: row.source_text
                for row in probe.scalars(
                    select(ReviewRow).where(ReviewRow.document_id == doc_id)
                ).all()
            }
        return read_text(session, document_id, pages, pdf_path=pdf_path, **kwargs)

    monkeypatch.setattr("app.services.page_text.get_row_text_with_report", probe_then_read)

    dedup_document(job_id)

    with get_sessionmaker()() as session:
        assert session.get(Job, job_id).state == "done"
    assert seen[1][0] == "", "nothing is committed for row 1 before row 1 has been read"
    assert seen[2][0] == "alpha beta gamma delta", (
        "row 1's text must be committed by the time row 2 is read"
    )


def test_a_keep_one_resolution_is_not_reopened_by_a_re_check(monkeypatch):
    """A re-check must not reopen a keep-one resolution.

    Rewritten 2026-08-06 with the scope change. keep_one sets include=False on every copy it did not
    keep, and dedup now reads only included rows - so the collapsed cluster has exactly one member
    left in scope, a cluster of one is not a duplicate set, and it simply does not come back. The
    reviewer's answer stands.

    This is a stronger guarantee than the old one, not a weaker one: previously the cluster re-formed
    every run and relied on dupe_primary surviving to present as resolved. Now there is nothing to
    re-form. Re-including the excluded copy puts it back in scope, which is the correct way to reopen
    the question deliberately."""
    doc_id = _make_user_and_doc(page_count=2)
    with get_sessionmaker()() as session:
        for idx, (include, primary) in enumerate([(True, True), (False, False)]):
            session.add(
                ReviewRow(
                    document_id=doc_id,
                    idx=idx,
                    start=idx + 1,
                    end=idx + 1,
                    category="1",
                    title="T",
                    date="-",
                    injury_date="-",
                    flag="-",
                    include=include,
                    dupe_group=1,
                    dupe_primary=primary,
                    source_text="alpha beta gamma delta epsilon zeta eta theta",
                )
            )
        session.commit()
        job_id = jobs.create_job(session, doc_id, "dedup", model="m", prompt_version="1").id

    monkeypatch.setattr("app.services.dedup.confirm_cluster", lambda members, model=None: members)

    dedup_document(job_id)

    with get_sessionmaker()() as session:
        rows = {
            r.idx: r
            for r in session.scalars(
                select(ReviewRow).where(ReviewRow.document_id == doc_id).order_by(ReviewRow.idx)
            ).all()
        }
    # The excluded copy was out of scope, so the pair cannot re-form and the resolved cluster stays
    # closed. Both rows end ungrouped rather than re-clustered.
    assert rows[0].dupe_group is None
    assert rows[1].dupe_group is None
    # The kept copy keeps its include; the resolution is not undone.
    assert rows[0].include is True
    assert rows[1].include is False


def _dedup_jobs(doc_id):
    with get_sessionmaker()() as session:
        return session.scalars(
            select(Job).where(Job.document_id == doc_id, Job.kind == "dedup")
        ).all()


def test_identify_does_not_start_a_duplicate_check(monkeypatch):
    """WHEN segment or classify completes, THE SYSTEM SHALL NOT enqueue a dedup job.

    Replaces three test_chain_dedup_* tests deleted with `_chain_dedup` on 2026-08-06. Duplicate
    detection is now started by the reviewer from the Duplicates tab, once they have chosen which
    sub-documents to summarize - checking documents nobody will summarize is work spent for nothing,
    and running it automatically means running it before the choice has been made.
    """
    import app.services.page_text as page_text_mod
    import app.services.segment_engine as se

    # This document has no file on disk, and the page-text pass now PROPAGATES a config failure
    # instead of swallowing it (Poppler cannot open a nonexistent path). Stub the pass out: this test
    # is about which jobs get enqueued, not OCR, and the OCR failure modes have their own dedicated tests.
    monkeypatch.setattr(page_text_mod, "populate_document", lambda *a, **k: 0)

    monkeypatch.setattr(se, "byte_budgeted_windows", lambda *a, **k: [(1, 2)])
    monkeypatch.setattr(
        se,
        "_window_rows",
        lambda pdf_path, ws, we: [
            dict(start=1, end=2, title="A", date="-", injury_date="-", flag="-")
        ],
    )

    # The real _categorize SETS row["category"]; a pass-through stub leaves the key absent and the
    # persistence step downstream raises KeyError, failing the job for the wrong reason.
    # Three-arg since the page-text store landed: _categorize(pdf_path, row, page_text_fn). **_kw so a
    # later parameter cannot turn this into a TypeError inside a pool worker, where it surfaces as an
    # opaque job failure rather than a signature error.
    def _fake_categorize(pdf_path, row, *_a, **_kw):
        row["category"] = "1"
        return row

    monkeypatch.setattr(se, "_categorize", _fake_categorize)
    monkeypatch.setattr(se.get_settings(), "verify_merge", False, raising=False)

    doc_id = _make_user_and_doc(page_count=2)
    with get_sessionmaker()() as session:
        job_id = jobs.create_job(session, doc_id, "segment", model="m", prompt_version="1").id

    segment_document(job_id)

    with get_sessionmaker()() as session:
        assert session.get(Job, job_id).state == "done"  # the identify itself still succeeded
    assert _dedup_jobs(doc_id) == []


# --- Finalizers: the parent worker writing a terminal state its dead work-horse could not ---------
#
# The gap these close, found live 2026-08-03: a force-stopped segment job sat "running" for 30
# minutes with RQ reporting STOPPED. The UI kept its bar spinning and the one-active-job index
# refused every new run on that document. `recover_orphans` would have reaped it, but it only runs
# at API startup, so the document stayed wedged until someone restarted the API.


class _FakeRQJob:
    """Only what the callbacks read. `id` differs from `args[0]` on purpose - that is the resumed
    summarize case, where correlating by RQ id instead of the DB job id would finalize nothing."""

    def __init__(self, db_job_id, rq_id="rq-fresh-id"):
        self.args = [db_job_id]
        self.id = rq_id


def _running_job(kind: str = "segment") -> tuple[str, int]:
    doc_id = _make_user_and_doc()
    with get_sessionmaker()() as session:
        job = jobs.create_job(session, doc_id, kind, model="m", prompt_version="1")
        job.state = "running"
        session.commit()
        return doc_id, job.id


def test_stopped_callback_finalizes_a_force_stopped_job():
    """Force stop kills the work-horse; the PARENT worker must write the terminal state."""
    from app.worker.finalizers import on_job_stopped

    doc_id, job_id = _running_job("segment")
    on_job_stopped(_FakeRQJob(job_id), None)

    with get_sessionmaker()() as session:
        job = session.get(Job, job_id)
        assert job.state == "cancelled"
        assert job.stage == "cancelled"
        assert job.finished_at is not None
        assert job.error is None  # a stop is not a fault
        # Same terminal state the COOPERATIVE stop writes, so the two paths cannot drift.
        assert session.get(Document, doc_id).status == jobs.STATUS_ON_CANCEL["segment"]


def test_stopped_callback_correlates_by_db_job_id_not_rq_id():
    """A resumed summarize runs under a fresh RQ id, so args[0] is the only reliable correlation."""
    from app.worker.finalizers import on_job_stopped

    _doc_id, job_id = _running_job("summarize")
    on_job_stopped(_FakeRQJob(job_id, rq_id="a-completely-different-rq-id"), None)

    with get_sessionmaker()() as session:
        assert session.get(Job, job_id).state == "cancelled"


def test_failure_callback_interrupts_an_abandoned_job():
    """A horse that died without reporting: RQ's abandoned-job cleanup calls this."""
    from app.worker.finalizers import on_job_failed

    doc_id, job_id = _running_job("segment")
    on_job_failed(_FakeRQJob(job_id), None, RuntimeError, RuntimeError("horse died"), None)

    with get_sessionmaker()() as session:
        assert session.get(Job, job_id).state == "interrupted"
        assert session.get(Document, doc_id).status == "interrupted"


def test_failure_callback_leaves_a_background_dedup_document_alone():
    """Mirrors orphan recovery: dedup runs while the reviewer works, so the document stays
    'reviewing'. Marking it interrupted would report a failed stage nobody was watching.

    The premise is set explicitly rather than borrowed from the enqueue. Enqueuing a dedup used to
    write "reviewing" itself, so this test happened to be handed its own starting condition - and
    that write is exactly the bug that let "Re-check duplicates" knock a summarized record back to
    "reviewing". Dedup now sets no stage at all, so the test has to say what it is testing.
    """
    from app.worker.finalizers import on_job_failed

    doc_id, job_id = _running_job("dedup")
    _set_document_status(doc_id, "reviewing")
    on_job_failed(_FakeRQJob(job_id), None, RuntimeError, RuntimeError("x"), None)

    with get_sessionmaker()() as session:
        assert session.get(Job, job_id).state == "interrupted"
        assert session.get(Document, doc_id).status == "reviewing"  # untouched


def test_failure_callback_does_not_overwrite_an_already_finalized_job():
    """The in-horse failure path fires for an ordinary exception too, AFTER _run has already
    written 'error'. Overwriting it with 'interrupted' would lose the user-facing message."""
    from app.worker.finalizers import on_job_failed

    _doc_id, job_id = _running_job("segment")
    with get_sessionmaker()() as session:
        job = session.get(Job, job_id)
        job.state, job.error = "error", "Something specific went wrong"
        session.commit()

    on_job_failed(_FakeRQJob(job_id), None, RuntimeError, RuntimeError("x"), None)

    with get_sessionmaker()() as session:
        job = session.get(Job, job_id)
        assert job.state == "error"
        assert job.error == "Something specific went wrong"


class _FakeKilledRQJob(_FakeRQJob):
    """What the killed-horse handler reads: the task name too, to tell a tracked job from the
    untracked reading of an upload."""

    def __init__(self, first_arg, func_name="app.worker.tasks.segment_document"):
        super().__init__(first_arg)
        self.func_name = func_name


def test_a_work_horse_the_system_killed_finalizes_its_job():
    """DEMONSTRATES the reported freeze (2026-11-13): the kernel killed an Identify's work-horse
    (out of memory). RQ ran no job callback for that death, so the row stayed `running` for days and
    Stop and Delete both refused. The handler RQ calls in the parent finalizes it at once."""
    from app.worker.finalizers import on_work_horse_killed

    doc_id, job_id = _running_job("segment")
    _set_document_status(doc_id, "segmenting")
    on_work_horse_killed(_FakeKilledRQJob(job_id), 448, 9, None)

    with get_sessionmaker()() as session:
        job = session.get(Job, job_id)
        assert job.state == "interrupted"
        assert job.finished_at is not None
        assert session.get(Document, doc_id).status == "interrupted"


def test_rq_calls_the_handler_when_it_reaps_a_killed_horse():
    """DEMONSTRATES the wiring through RQ's own worker: `handle_work_horse_killed` is what
    `monitor_work_horse` calls when the fork dies unexpectedly, and it hands the job to the handler
    the worker was built with."""
    from rq import Queue
    from rq.worker import RoundRobinWorker

    from app.worker.finalizers import on_work_horse_killed
    from app.worker.queues import get_redis

    _doc_id, job_id = _running_job("segment")
    redis = get_redis()
    queue = Queue("killed-horse-test", connection=redis)
    rq_job = queue.enqueue("app.worker.tasks.segment_document", job_id, job_id=f"killed-{job_id}")
    try:
        worker = RoundRobinWorker(
            [queue], connection=redis, work_horse_killed_handler=on_work_horse_killed
        )
        worker.handle_work_horse_killed(rq_job, 448, 9, None)
        with get_sessionmaker()() as session:
            assert session.get(Job, job_id).state == "interrupted"
    finally:
        queue.empty()


def test_the_entrypoint_registers_the_killed_horse_handler(monkeypatch):
    """DEMONSTRATES: the worker every container runs is built with the handler."""
    from app.worker import __main__ as worker_main
    from app.worker.finalizers import on_work_horse_killed

    monkeypatch.setattr(worker_main, "RoundRobinWorker", _FakeWorker)
    monkeypatch.setattr(worker_main, "_user_ids", lambda: [2])
    worker_main.main(["summarize"])
    assert _FakeWorker.last["kwargs"]["work_horse_killed_handler"] is on_work_horse_killed


def test_a_killed_reading_of_an_upload_has_no_job_to_finalize():
    """GUARD: reading an uploaded record (the `ocr` queue) has no jobs row; its first argument is a
    document id, which must not be mistaken for one - nor touch a job of that document."""
    from app.worker.finalizers import on_work_horse_killed

    doc_id, job_id = _running_job("segment")
    upload = _FakeKilledRQJob(doc_id, func_name="app.worker.tasks.ocr_uploaded_document")
    on_work_horse_killed(upload, 1, 9, None)

    with get_sessionmaker()() as session:
        assert session.get(Job, job_id).state == "running"


def test_a_killed_horse_never_overwrites_an_outcome_already_written():
    """GUARD: the same single writer as every other path - a job that already ended keeps its
    outcome."""
    from app.worker.finalizers import on_work_horse_killed

    _doc_id, job_id = _running_job("summarize")
    with get_sessionmaker()() as session:
        session.get(Job, job_id).state = "done"
        session.commit()

    on_work_horse_killed(_FakeKilledRQJob(job_id), 1, 9, None)

    with get_sessionmaker()() as session:
        assert session.get(Job, job_id).state == "done"


def test_mark_terminal_transitions_once_under_a_race():
    """RQ runs the stopped callback AND handle_job_failure for a single stop, and at the worker
    counts this is heading for, parent workers finalize concurrently. First writer wins."""
    _doc_id, job_id = _running_job("segment")

    with get_sessionmaker()() as session:
        assert jobs.mark_terminal(session, job_id, "cancelled", stage="cancelled") is True
    with get_sessionmaker()() as session:
        assert jobs.mark_terminal(session, job_id, "interrupted") is False

    with get_sessionmaker()() as session:
        assert session.get(Job, job_id).state == "cancelled"  # the second call changed nothing


# Boot recovery and the single terminal writer. `mark_terminal`'s docstring names this function as
# one of the racers it exists to serialise - "abandoned-job cleanup can overlap boot-time orphan
# recovery" - and `test_mark_terminal_transitions_once_under_a_race` pins that a cancelled job
# cannot be overwritten as interrupted. Recovery was the one party still hand-writing the
# transition, so it had no conditional UPDATE and could do exactly that.


class _RQStatus:
    """The one thing recovery asks an RQ job for."""

    def __init__(self, status: str):
        self._status = status

    def get_status(self, refresh: bool = False) -> str:
        return self._status


def test_recover_orphans_does_not_overwrite_an_outcome_another_writer_committed(monkeypatch):
    """WHEN a stop is finalized while boot recovery is mid-sweep, THE SYSTEM SHALL keep the stop.

    The window is real rather than theoretical: recovery SELECTs every active job, then makes one
    Redis round-trip per job before writing, so a Force stop landing anywhere in that loop is
    concurrent with it. A deploy restarting the API while a reviewer presses stop is all it takes.

    Overwriting reported the reviewer's own deliberate cancel as a worker crash, and left the row
    internally contradictory - `state = "interrupted"` beside `stage = "cancelled"` - because the
    hand-written version set the state and not the stage.
    """
    import rq.job

    from app.worker.recovery import recover_orphans

    _doc_id, job_id = _running_job("segment")

    def fetch(_rq_id, *_args, **_kwargs):
        # The race, made deterministic: the stop lands between recovery's SELECT and its write.
        with get_sessionmaker()() as other:
            assert jobs.mark_terminal(other, job_id, "cancelled", stage="cancelled") is True
        return _RQStatus("stopped")

    monkeypatch.setattr(rq.job.Job, "fetch", staticmethod(fetch))

    with get_sessionmaker()() as session:
        assert recover_orphans(session) == 0  # nothing was reaped BY US

    with get_sessionmaker()() as session:
        job = session.get(Job, job_id)
        assert job.state == "cancelled"
        assert job.stage == "cancelled"


def test_recover_orphans_returns_only_what_it_committed(monkeypatch):
    """WHEN Redis goes away mid-sweep, THE SYSTEM SHALL return a count that matches the database.

    It used to commit once after the loop and return early on a Redis error, so a blip returned a
    non-zero count for jobs the session then discarded unwritten - and startup logged "interrupted
    N stale job(s)" having interrupted none of them. Nothing downstream reads that count, so the
    only symptom was a log line asserting work that had not happened.
    """
    import rq.job
    from redis.exceptions import RedisError
    from rq.exceptions import NoSuchJobError

    from app.worker.recovery import recover_orphans

    job_ids = [_running_job("segment")[1] for _ in range(2)]
    calls = {"n": 0}

    def fetch(_rq_id, *_args, **_kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise NoSuchJobError  # a genuine orphan: RQ has no record of it
        raise RedisError("blip")  # and Redis goes away before the next one

    monkeypatch.setattr(rq.job.Job, "fetch", staticmethod(fetch))

    with get_sessionmaker()() as session:
        reaped = recover_orphans(session)

    with get_sessionmaker()() as session:
        persisted = sum(1 for jid in job_ids if session.get(Job, jid).state == "interrupted")
    assert reaped == persisted == 1


def test_enqueue_registers_both_finalizer_callbacks():
    """The wiring itself: without these on the RQ job, nothing finalizes a killed horse."""
    from app.worker.finalizers import on_job_failed, on_job_stopped

    doc_id = _make_user_and_doc()
    with get_sessionmaker()() as session:
        job = jobs.enqueue(session, doc_id, "segment", model="m", prompt_version="1")
        queue = queue_for("segment", session.get(Document, doc_id).user_id)
        rq_job = queue.fetch_job(str(job.id))
    try:
        assert rq_job.stopped_callback is on_job_stopped
        assert rq_job.failure_callback is on_job_failed
    finally:
        queue.empty()  # don't leave a job for a real worker to pick up


def test_the_work_horse_replaces_the_pool_it_inherited_before_any_query(monkeypatch):
    """WHEN a job runs in a work-horse, THE SYSTEM SHALL replace the inherited connection pool
    before issuing any SQL, and SHALL NOT close the parent's connections.

    Found live, and it silently defeated the whole force-stop fix: the parent worker opens a pooled
    connection before forking (`app.worker.__main__._user_ids` enumerates queue lanes), the horse
    inherits that socket, and Force stop SIGKILLs the horse mid-transaction. The parent's stopped
    callback then checks out the same connection and dies on
    "can't change 'autocommit' now: connection in transaction status INTRANS" - which pool_pre_ping
    cannot recover, because psycopg raises ProgrammingError rather than a disconnect error.

    Asserted as ORDER, not just "dispose was called": disposing after the first query would leave the
    inherited connection already used and the bug intact. `close=False` is equally load-bearing - the
    default True would close the PARENT's sockets from the child and break the worker that forked us.
    """
    from sqlalchemy import event

    from app.db import get_engine
    from app.worker.tasks import _run

    doc_id = _make_user_and_doc()
    with get_sessionmaker()() as session:
        job_id = jobs.create_job(session, doc_id, "segment", model="m", prompt_version="1").id
        session.commit()

    engine = get_engine()
    timeline: list[str] = []
    close_kwargs: list = []
    real_dispose = engine.dispose

    def spy_dispose(close=True):
        timeline.append("dispose")
        close_kwargs.append(close)
        return real_dispose(close=close)

    def on_sql(*_args, **_kwargs):
        timeline.append("sql")

    monkeypatch.setattr(engine, "dispose", spy_dispose)
    event.listen(engine, "before_cursor_execute", on_sql)
    try:
        _run(job_id, lambda session, job, report: report("segmenting", 1, 1))
    finally:
        event.remove(engine, "before_cursor_execute", on_sql)

    assert timeline, "neither a dispose nor a query was observed"
    assert timeline[0] == "dispose", f"queried before replacing the inherited pool: {timeline[:3]}"
    assert close_kwargs == [False], "close must be False or the child closes the parent's sockets"


# The finalizers' defensive branches. These are not padding: D5 was a DB error inside on_job_stopped,
# and it reached the reviewer as "nothing happened" precisely because the except swallowed it. What the
# callback must never do is raise, because RQ re-raises out of the parent worker's monitoring loop -
# that would turn one failed finalization into a worker that stops monitoring every other job.
class _UncorrelatableRQJob:
    """An RQ job whose first argument is not a DB job id - the correlation the finalizers depend on."""

    def __init__(self, args):
        self.args = args
        self.id = "rq-uncorrelatable"


@pytest.mark.parametrize("args", [[], ["not-a-number"], [None]])
def test_finalizers_ignore_a_job_they_cannot_correlate(args):
    """WHEN an RQ job carries no usable DB job id, THE SYSTEM SHALL log and return, NOT raise."""
    from app.worker.finalizers import on_job_failed, on_job_stopped

    on_job_stopped(_UncorrelatableRQJob(args), None)
    on_job_failed(_UncorrelatableRQJob(args), None, RuntimeError, RuntimeError("x"), None)


def test_stopped_callback_ignores_a_job_row_that_no_longer_exists():
    """A document deleted between the kill and the callback must not take the worker down with it."""
    from app.worker.finalizers import on_job_stopped

    on_job_stopped(_FakeRQJob(2_000_000_001), None)


def test_a_callback_that_cannot_reach_the_database_does_not_raise(monkeypatch):
    """WHEN finalizing raises, THE SYSTEM SHALL swallow and log it rather than propagate into RQ.

    This is the D5 shape exactly: the callback ran, could not reach the database, and the run looked
    to the reviewer as though the stop had done nothing. Swallowing is still correct - boot orphan
    recovery is the backstop - but it must be swallowing, not crashing the parent worker.
    """
    from app.worker import finalizers

    def boom():
        raise RuntimeError("connection in transaction status INTRANS")

    monkeypatch.setattr(finalizers, "get_sessionmaker", lambda: boom)

    doc_id, job_id = _running_job("segment")
    finalizers.on_job_stopped(_FakeRQJob(job_id), None)
    finalizers.on_job_failed(_FakeRQJob(job_id), None, RuntimeError, RuntimeError("x"), None)

    # Nothing was written, and nothing escaped.
    with get_sessionmaker()() as session:
        assert session.get(Job, job_id).state == "running"


def test_mark_terminal_is_a_no_op_for_a_job_that_does_not_exist():
    """Boot recovery and the callbacks can both name a job that has since been deleted."""
    with get_sessionmaker()() as session:
        assert jobs.mark_terminal(session, 2_000_000_002, "cancelled") is False


def test_a_failed_dispatch_marks_the_job_interrupted_instead_of_leaving_it_queued(monkeypatch):
    """WHEN the RQ dispatch fails, THE SYSTEM SHALL mark the job and document interrupted, and re-raise.

    A job left `queued` with nothing enqueued is the worst outcome: the one-active-job index blocks
    every retry, so the document is wedged by a job no worker will ever pick up.
    """
    from app.services import jobs as jobs_mod

    def boom(*_a, **_kw):
        raise RuntimeError("redis is down")

    monkeypatch.setattr(jobs_mod, "queue_for", boom, raising=False)
    monkeypatch.setattr("app.worker.queues.queue_for", boom)

    doc_id = _make_user_and_doc()
    with get_sessionmaker()() as session:
        with pytest.raises(RuntimeError):
            jobs.enqueue(session, doc_id, "segment", model="m", prompt_version="1")

    with get_sessionmaker()() as session:
        job = session.scalars(
            select(Job).where(Job.document_id == doc_id).order_by(Job.id.desc())
        ).first()
        assert job.state == "interrupted"
        assert job.finished_at is not None
        assert session.get(Document, doc_id).status == "interrupted"


def test_a_failed_dedup_dispatch_leaves_the_document_status_alone(monkeypatch):
    """WHEN a duplicate-check dispatch fails, THE SYSTEM SHALL interrupt the job, leave the
    document's status as it was, and raise QueueUnavailable.

    A duplicate check is advisory: it never moves the stage the UI shows (STATUS_ON_ENQUEUE["dedup"]
    is None), and every other failure path moves a document only out of a stage its own job put it
    in (INTERRUPTIBLE_DOCUMENT_STATUSES). This path alone set "interrupted" unconditionally, so a
    Redis outage while re-checking duplicates flipped a finished record to Interrupted.
    """

    def boom(*_a, **_kw):
        raise RuntimeError("redis is down")

    monkeypatch.setattr("app.worker.queues.queue_for", boom)

    doc_id = _make_user_and_doc()
    with get_sessionmaker()() as session:
        session.get(Document, doc_id).status = "done"
        session.commit()

    with get_sessionmaker()() as session:
        with pytest.raises(jobs.QueueUnavailable):
            jobs.enqueue(session, doc_id, "dedup", model="m", prompt_version="1")

    with get_sessionmaker()() as session:
        job = session.scalars(
            select(Job).where(Job.document_id == doc_id).order_by(Job.id.desc())
        ).first()
        assert job.state == "interrupted"
        assert session.get(Document, doc_id).status == "done"


def test_a_summarize_job_pins_all_three_models_at_creation():
    """WHEN a summarize job is created on the Gemini path with default settings, THE SYSTEM SHALL
    store the body, title and audit models on the job - so a config change mid-run cannot split one
    delivered document across two models."""
    doc_id = _make_user_and_doc()
    settings = get_settings()
    with get_sessionmaker()() as session:
        job = jobs.create_job(
            session,
            doc_id,
            "summarize",
            model=settings.model_for("body"),
            prompt_version="3",
        )
        assert job.model == "gemini-3.5-flash"
        assert job.title_model == "gemini-2.5-flash"
        assert job.audit_model == "gemini-2.5-flash"


def test_a_non_summarize_job_pins_no_title_or_audit_model():
    """WHEN a job of any other kind is created, THE SYSTEM SHALL leave title_model and audit_model
    NULL - segmentation and dedup make no title or audit call, so a value there would be fiction."""
    doc_id = _make_user_and_doc()
    with get_sessionmaker()() as session:
        job = jobs.create_job(
            session, doc_id, "segment", model="gemini-2.5-flash", prompt_version="3"
        )
        assert job.title_model is None
        assert job.audit_model is None


def test_job_creation_records_a_prompt_fingerprint():
    """WHEN a job is created, THE SYSTEM SHALL stamp the fingerprint of the prompt set in play, so
    provenance no longer depends on a hand-bumped constant."""
    doc_id = _make_user_and_doc()
    with get_sessionmaker()() as session:
        job = jobs.create_job(
            session, doc_id, "segment", model="gemini-2.5-flash", prompt_version="3"
        )
        assert job.prompt_fingerprint
        assert len(job.prompt_fingerprint) == 12


def test_a_provenance_failure_never_blocks_a_job(monkeypatch):
    """WHEN the prompt set cannot be resolved, THE SYSTEM SHALL still create the job and leave the
    fingerprint NULL. Provenance is a record, not a gate - a job that refuses to start because its
    stamp failed is strictly worse than a job carrying no stamp.

    Breaks the hashing INSIDE job_prompt_fingerprint rather than replacing the whole function,
    because the fail-safe under test is that function's own try/except; swapping the function out
    would only prove the monkeypatch works."""
    doc_id = _make_user_and_doc()

    def boom(*_a, **_k):
        raise RuntimeError("prompt resolution exploded")

    monkeypatch.setattr("app.services.provenance.fingerprint", boom)
    with get_sessionmaker()() as session:
        job = jobs.create_job(session, doc_id, "segment", model="m", prompt_version="3")
        assert job.id is not None
        assert job.prompt_fingerprint is None


def test_summarize_document_flags_a_fallback_body_for_manual_check(monkeypatch):
    """A row answered by the fallback model was produced by a LESSER model than the job asked for, so
    the reviewer gets the same chip as a truncated body rather than only a line in the worker log."""
    import app.services.summarize_engine as se

    monkeypatch.setattr(
        se,
        "summarize_row",
        lambda pdf_path, row, model=None, prompt=None, standalone_studies=None, **_kw: {
            "summaryTitle": "T (Pages 1-1)",
            "summaryDate": "-",
            "summaryText": "body written by the fallback",
            "manualCheck": "",
            "truncated": False,
            "sourceText": "x",
            "model": "gemini-3.5-flash",
            "bodyFallbackFrom": "gemini-2.5-pro",
        },
    )
    doc_id = _make_user_and_doc()
    with get_sessionmaker()() as session:
        session.add(
            ReviewRow(
                document_id=doc_id,
                idx=0,
                start=1,
                end=1,
                category="1",
                title="A",
                date="-",
                injury_date="-",
                flag="-",
                include=True,
            )
        )
        session.commit()
        job_id = jobs.create_job(
            session, doc_id, "summarize", model="gemini-2.5-pro", prompt_version="1"
        ).id

    summarize_document(job_id)
    with get_sessionmaker()() as session:
        summaries = session.scalars(select(Summary).where(Summary.document_id == doc_id)).all()
        assert len(summaries) == 1
        assert summaries[0].manual_check is True
        # The row records what ANSWERED while the job records what was asked for; the pair is the
        # after-the-fact surface for a downgrade, with no schema change.
        assert summaries[0].model == "gemini-3.5-flash"
        assert session.get(Job, job_id).model == "gemini-2.5-pro"


def _seg_row(start, category):
    return {
        "start": start,
        "end": start,
        "category": category,
        "title": "A",
        "date": "-",
        "injury_date": "-",
        "flag": "-",
        "suggest_merge": False,
    }


def test_a_missing_ocr_binary_fails_the_segment_job(monkeypatch):
    """WHEN population fails because Tesseract is MISSING, THE SYSTEM SHALL fail the segment job.

    The population call is deliberately best-effort - "a failure here must not fail the job - every
    reader falls back to extracting on demand". That holds for a transient failure and is exactly wrong
    for a missing binary: NO reader can fall back, because nothing can extract. Left swallowed, the
    document segments with no text at all and the operator meets the problem downstream as a Vertex 400
    naming nothing about OCR. `_run` already turns this exception into a friendly "OCR" job error - the
    wrapper was the only thing standing between the two.
    """
    import app.services.page_text as page_text_mod
    import app.services.segment_engine as se

    def missing_binary(session, document_id, pdf_path, total_pages, workers=None, progress=None):
        raise OcrUnavailableError("no tesseract on this host")

    monkeypatch.setattr(page_text_mod, "populate_document", missing_binary)
    # Whether segmentation was REACHED is the precise signal. Asserting on the error message alone
    # cannot discriminate: the test document's stored_path does not exist, so a later real OCR attempt
    # raises OcrUnavailableError from Poppler too, and the job would show an "OCR" error either way.
    ran = []
    monkeypatch.setattr(
        se,
        "run_segmentation",
        lambda pdf_path, total_pages, progress=None, page_text_fn=None: (
            ran.append(True),
            [_seg_row(1, "1")],
        )[1],
    )
    doc_id = _make_user_and_doc()
    with get_sessionmaker()() as session:
        job_id = jobs.create_job(session, doc_id, "segment", model="m", prompt_version="1").id

    segment_document(job_id)
    assert ran == [], "a config failure must stop the job BEFORE segmentation, not merely log"
    with get_sessionmaker()() as session:
        job = session.get(Job, job_id)
        assert job.state == "error"
        assert "OCR" in job.error  # friendly, and it names the real subsystem
        assert session.get(Document, doc_id).status == "error"


def test_any_other_population_failure_stays_best_effort(monkeypatch):
    """The other half of the pair: a TRANSIENT population failure must still let the job finish, because
    every reader really can fall back to extracting on demand. Pinned so narrowing the catch cannot
    quietly become removing it."""
    import app.services.page_text as page_text_mod
    import app.services.segment_engine as se

    def transient(session, document_id, pdf_path, total_pages, workers=None, progress=None):
        raise RuntimeError("one page timed out")

    monkeypatch.setattr(page_text_mod, "populate_document", transient)
    monkeypatch.setattr(
        se,
        "run_segmentation",
        lambda pdf_path, total_pages, progress=None, page_text_fn=None: [_seg_row(1, "1")],
    )
    doc_id = _make_user_and_doc()
    with get_sessionmaker()() as session:
        job_id = jobs.create_job(session, doc_id, "segment", model="m", prompt_version="1").id

    segment_document(job_id)
    with get_sessionmaker()() as session:
        assert session.get(Job, job_id).state == "done"
        assert session.get(Document, doc_id).status == "reviewing"


# --- C9: an unreadable row is DELIVERED with a notice, and still asks the reviewer to look ---------


def _notice_output(row, pages) -> dict:
    """summarize_row's output for a row where NOTHING could be read: the body IS the notice, and no
    model is credited with writing it."""
    import app.services.summarize_engine as se

    return {
        "summaryTitle": f"T{row['start']} (Pages {row['start']}-{row['end']})",
        "summaryDate": "-",
        "summaryText": se.unreadable_notice(pages),
        "manualCheck": "",
        "sourceText": None,
        "model": None,
        "unreadablePages": list(pages),
        "noticeOnly": True,
    }


def _partial_output(row, pages) -> dict:
    """summarize_row's output for a row summarized off its READABLE pages, notice appended."""
    import app.services.summarize_engine as se

    out = _ok_output(row)
    out.update(
        {
            "summaryText": f"body{row['start']} {se.partial_unreadable_notice(pages)}",
            "model": "gemini-2.5-pro",
            "unreadablePages": list(pages),
            "noticeOnly": False,
        }
    )
    return out


def _stale_notice(doc_id, job_id, **over) -> Summary:
    """A notice Summary left by a previous run, as the reconciliation would find it."""
    fields = {
        "document_id": doc_id,
        "job_id": job_id,
        "idx": 0,
        "title": "OLD",
        "date": "-",
        "text": "a stale notice",
        "unreadable": True,
        "model": None,
        "row_start": 1,
        "row_end": 1,
        "row_category": "1",
    }
    fields.update(over)
    return Summary(**fields)


def test_a_notice_row_is_delivered_and_the_job_still_needs_attention(monkeypatch):
    """Two signals for two audiences: the notice tells the READER what happened, the banner tells the
    REVIEWER to re-run text recognition or exclude the row before delivering. Dropping the banner
    would remove the only thing today that says a page was lost."""
    import app.services.summarize_engine as se

    monkeypatch.setattr(
        se,
        "summarize_row",
        lambda pdf_path, row, *a, **k: _notice_output(row, [int(row["start"])]),
    )

    doc_id, job_id = _doc_with_summarize_rows(2)
    summarize_document(job_id)

    with get_sessionmaker()() as session:
        job = session.get(Job, job_id)
        assert job.state == "needs_attention"
        summaries = session.scalars(
            select(Summary).where(Summary.document_id == doc_id).order_by(Summary.idx)
        ).all()
        assert len(summaries) == 2  # both rows DELIVERED - neither vanished from the report
        assert all(s.unreadable is True for s in summaries)
        assert all(s.model is None for s in summaries)  # no model wrote these bodies
        assert "unintelligible" in summaries[0].text.lower()
        # Pool completion order is not fixed, so compare as a set.
        assert sorted(r["pages"] for r in job.attention["rows"]) == ["1-1", "2-2"]
        assert "could not read page" in job.attention["rows"][0]["reason"]


def test_a_partially_unreadable_row_is_flagged_but_the_job_completes(monkeypatch):
    """It carries a real summary AND the appended notice, so there is nothing for the reviewer to
    recover: the flag is for querying later, not for prompting now."""
    import app.services.summarize_engine as se

    monkeypatch.setattr(
        se, "summarize_row", lambda pdf_path, row, *a, **k: _partial_output(row, [1])
    )

    doc_id, job_id = _doc_with_summarize_rows(1)
    summarize_document(job_id)

    with get_sessionmaker()() as session:
        job = session.get(Job, job_id)
        assert job.state == "done"
        assert job.progress()["attention"] is None  # no banner: nothing to act on
        summary = session.scalars(select(Summary).where(Summary.document_id == doc_id)).one()
        assert summary.unreadable is True
        assert summary.model == "gemini-2.5-pro"  # a model DID write this body
        assert "not covered by this summary" in summary.text


def test_summarize_again_re_reads_a_notice_row_instead_of_reusing_it(monkeypatch):
    """The banner tells the reviewer to "summarize again". Skip-done reuse would make that a no-op,
    and a transient Tesseract timeout would become permanent by having been DELIVERED - the failure
    page_text.py guards against in four separate places."""
    import app.services.summarize_engine as se

    calls: list[int] = []

    def fake(pdf_path, row, model=None, prompt=None, standalone_studies=None, **_kw):
        calls.append(int(row["start"]))
        return _ok_output(row)

    monkeypatch.setattr(se, "summarize_row", fake)

    doc_id, job_id = _doc_with_summarize_rows(1)
    with get_sessionmaker()() as session:
        session.add(_stale_notice(doc_id, job_id))
        session.commit()

    summarize_document(job_id)

    assert calls == [1]  # re-read, NOT skipped as already done
    with get_sessionmaker()() as session:
        summary = session.scalars(select(Summary).where(Summary.document_id == doc_id)).one()
        assert summary.unreadable is False  # the retry recovered the page
        assert summary.text == "body1"


def test_a_reviewer_edited_notice_row_is_left_alone(monkeypatch):
    """Having corrected the entry by hand, the reviewer does not want it replaced by a fresh notice."""
    import app.services.summarize_engine as se

    calls: list[int] = []

    def fake(pdf_path, row, model=None, prompt=None, standalone_studies=None, **_kw):
        calls.append(int(row["start"]))
        return _ok_output(row)

    monkeypatch.setattr(se, "summarize_row", fake)

    doc_id, job_id = _doc_with_summarize_rows(1)
    with get_sessionmaker()() as session:
        session.add(_stale_notice(doc_id, job_id, edited_text="reviewer wording"))
        session.commit()

    summarize_document(job_id)

    assert calls == []  # reused, so the hand-written correction survives
    with get_sessionmaker()() as session:
        summary = session.scalars(select(Summary).where(Summary.document_id == doc_id)).one()
        assert summary.edited_text == "reviewer wording"


def test_a_partially_unreadable_summary_is_reused_like_any_other(monkeypatch):
    """It holds real clinical content, so discarding it to re-OCR on every run would be a regression
    rather than a retry. Only a notice-ONLY row (model NULL) is re-read."""
    import app.services.summarize_engine as se

    calls: list[int] = []

    def fake(pdf_path, row, model=None, prompt=None, standalone_studies=None, **_kw):
        calls.append(int(row["start"]))
        return _ok_output(row)

    monkeypatch.setattr(se, "summarize_row", fake)

    doc_id, job_id = _doc_with_summarize_rows(1)
    with get_sessionmaker()() as session:
        session.add(_stale_notice(doc_id, job_id, model="gemini-2.5-pro", text="real body"))
        session.commit()

    summarize_document(job_id)

    assert calls == []
    with get_sessionmaker()() as session:
        summary = session.scalars(select(Summary).where(Summary.document_id == doc_id)).one()
        assert summary.text == "real body"  # the clinical content was not thrown away


def test_a_notice_row_is_not_counted_as_proof_the_model_answers(monkeypatch):
    """`generated` gates the give-up guard, and a notice involves no model call at all. Counting it
    would break `generated == 0` on a document whose every real row is being refused, so the job
    would pause and auto-resume into the same refusal - the 96-minute grind the guard prevents."""
    from google.genai import errors

    import app.services.summarize_engine as se
    from app.worker import tasks as tasks_mod

    def fake(pdf_path, row, model=None, prompt=None, standalone_studies=None, **_kw):
        if int(row["start"]) == 1:
            return _notice_output(row, [1])  # delivered, but no model answered for it
        raise errors.ClientError(429, {"error": {"code": 429, "message": "rate limited, retry"}})

    monkeypatch.setattr(se, "summarize_row", fake)
    monkeypatch.setattr(tasks_mod, "queue_for", lambda kind, user_id=None: _NoopQueue())
    monkeypatch.setattr(get_settings(), "summarize_pause_after", 99)
    monkeypatch.setattr(get_settings(), "summarize_giveup_after_failures", 3)

    doc_id, job_id = _doc_with_summarize_rows(8)
    summarize_document(job_id)

    with get_sessionmaker()() as session:
        job = session.get(Job, job_id)
        # needs_attention (gave up), NOT paused: the notice was not a model success.
        assert job.state == "needs_attention"
        assert "AI service" in (job.error or "")
        # The notice row is still kept - giving up never discards delivered work.
        summaries = session.scalars(select(Summary).where(Summary.document_id == doc_id)).all()
        assert [s.row_start for s in summaries] == [1]


def test_the_worker_seeds_each_row_with_the_pages_that_failed_extraction(monkeypatch):
    """summarize_engine is DB-free, so the pages `page_texts` records as failed reach it as row data.
    One query for the whole document, sliced to each row's own range."""
    import app.services.summarize_engine as se
    from app.models import PageText

    seen: dict[int, list] = {}

    def fake(pdf_path, row, model=None, prompt=None, standalone_studies=None, **_kw):
        seen[int(row["start"])] = row.get("unreadable_pages")
        return _ok_output(row)

    monkeypatch.setattr(se, "summarize_row", fake)

    doc_id, job_id = _doc_with_summarize_rows(3)  # rows 1-1, 2-2, 3-3
    with get_sessionmaker()() as session:
        session.add(PageText(document_id=doc_id, page=2, text="", extract_ok=False, char_count=0))
        session.add(
            PageText(document_id=doc_id, page=3, text="fine", extract_ok=True, char_count=4)
        )
        session.commit()

    summarize_document(job_id)

    assert seen[1] == []  # nothing failed inside this row's range
    assert seen[2] == [2]  # the failed page, sliced to the row that owns it
    assert seen[3] == []  # stored successfully, so never reported as unreadable


def test_pipeline_workers_agrees_between_config_and_compose():
    """WHEN the summarize row concurrency is changed, THE SYSTEM SHALL change it in both places.

    `docker-compose.yml` passes PIPELINE_WORKERS explicitly, so a container reads the COMPOSE default
    and never the one in `config.py`. Editing config alone changes nothing on a deployed box.
    `DUPE_SIMILARITY_OVERRIDE` is that exact bug in this tree's history - config said 0.99, compose
    said 0.90, and production ran 0.90 from #81 until the key was finally added to the box `.env` on
    2026-08-25. The same guard already exists for PAGE_TEXT_WORKERS; this adds it for the setting that
    governs summarize throughput.
    """
    import re
    from pathlib import Path

    from app.config import get_settings

    compose = Path(__file__).resolve().parents[2] / "docker-compose.yml"
    match = re.search(
        r"PIPELINE_WORKERS:\s*\$\{PIPELINE_WORKERS:-(\d+)\}", compose.read_text(encoding="utf-8")
    )
    assert match, "docker-compose.yml no longer passes PIPELINE_WORKERS"
    assert int(match.group(1)) == get_settings().pipeline_workers, (
        "docker-compose.yml and config.py disagree on PIPELINE_WORKERS, so a deployed container "
        "would use the compose value and ignore the code default"
    )


# ---------------------------------------------------------------------------------------------
# The end-versus-pause decision must not depend on completion order.
#
# Every row is submitted up front and results arrive through `drain_pool`, which is `as_completed`.
# The give-up guard is `generated == 0 and transient_failures >= giveup_after_failures`, so before
# this fix, hitting the threshold cancelled the queued rows and broke immediately - throwing away the
# results of rows that were already RUNNING, which `cancel()` cannot stop. Whether the job ENDED or
# PAUSED therefore turned on whether the failures happened to complete before a success.
#
# Measured on 2026-08-25. Against `origin/main`, with the lane count varied explicitly, the
# end-versus-pause test below fails on 8 of 8 runs at 8 lanes and 6 of 8 at 5 lanes, and passes at 1
# and 2. Separately, raising the config default to 5 made the two pre-existing give-up tests fail on
# 3 of 6 runs. So the bug is LATENT at the shipped concurrency of 2 - which is why nothing had caught
# it - and becomes probable as soon as the lane count is raised, i.e. exactly when the summarize
# throughput lever recorded in `config.py` is taken.
# ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("lanes", [1, 2, 5, 8])
def test_one_success_keeps_the_job_paused_at_any_concurrency(monkeypatch, lanes):
    """WHILE at least one row has succeeded, THE SYSTEM SHALL pause rather than end - whatever the
    lane count, and whatever order the results land in."""
    from google.genai import errors

    import app.services.summarize_engine as se
    from app.worker import tasks as tasks_mod

    def fake(pdf_path, row, model=None, prompt=None, standalone_studies=None, **_kw):
        if int(row["start"]) == 1:
            return _ok_output(row)
        raise errors.ClientError(429, {"error": {"code": 429, "message": "rate limited, retry"}})

    class _FakeQueue:
        def enqueue_in(self, td, fn, arg, job_timeout=None, on_stopped=None, on_failure=None):
            return type("_J", (), {"id": "rq-resume-1"})()

    monkeypatch.setattr(se, "summarize_row", fake)
    monkeypatch.setattr(tasks_mod, "queue_for", lambda kind, user_id=None: _FakeQueue())
    monkeypatch.setattr(get_settings(), "summarize_pause_after", 99)
    monkeypatch.setattr(get_settings(), "summarize_giveup_after_failures", 3)
    monkeypatch.setattr(get_settings(), "pipeline_workers", lanes)

    doc_id, job_id = _doc_with_summarize_rows(12)
    summarize_document(job_id)

    with get_sessionmaker()() as session:
        job = session.get(Job, job_id)
        assert job.state == "paused", (
            f"at {lanes} lanes the job ended instead of pausing, even though a row succeeded"
        )
        summaries = session.scalars(select(Summary).where(Summary.document_id == doc_id)).all()
        assert len(summaries) == 1
        assert summaries[0].row_start == 1


@pytest.mark.parametrize("lanes", [1, 2, 5, 8])
def test_a_model_refusing_everything_still_ends_the_job(monkeypatch, lanes):
    """The other direction, so the fix does not simply make give-up unreachable: with NO row
    succeeding, the job must still END rather than pause into a resume loop."""
    from google.genai import errors

    import app.services.summarize_engine as se
    from app.worker import tasks as tasks_mod

    def fake(pdf_path, row, model=None, prompt=None, standalone_studies=None, **_kw):
        raise errors.ClientError(429, {"error": {"code": 429, "message": "rate limited, retry"}})

    class _FakeQueue:
        def enqueue_in(self, td, fn, arg, job_timeout=None, on_stopped=None, on_failure=None):
            return type("_J", (), {"id": "rq-resume-1"})()

    monkeypatch.setattr(se, "summarize_row", fake)
    monkeypatch.setattr(tasks_mod, "queue_for", lambda kind, user_id=None: _FakeQueue())
    monkeypatch.setattr(get_settings(), "summarize_pause_after", 99)
    monkeypatch.setattr(get_settings(), "summarize_giveup_after_failures", 3)
    monkeypatch.setattr(get_settings(), "pipeline_workers", lanes)

    _doc_id, job_id = _doc_with_summarize_rows(12)
    summarize_document(job_id)

    with get_sessionmaker()() as session:
        assert session.get(Job, job_id).state == "needs_attention"


@pytest.mark.parametrize("lanes", [1, 5])
def test_giving_up_does_not_report_the_skipped_rows_as_failures(monkeypatch, lanes):
    """The rows we cancel are SKIPPED, not broken. `as_completed` yields cancelled futures and
    `.result()` on one raises CancelledError, so without an explicit guard every skipped row would be
    classified as a permanent failure and reported to the reviewer as a document that could not be
    summarized.

    Asserts the reported REASONS rather than the row COUNT. The count is not a property the executor
    guarantees: every row is submitted up front, so how many have already run by the time the
    threshold trips is timing. This mock refuses instantly, so at one lane the single worker can drain
    all thirty work items before the main thread observes the third failure, and `cancel()` then
    cancels nothing. Two earlier versions of this test asserted a count - `< 10` at any lane count
    (failed about 1 run in 18 under load) and then an exact 3 at one lane (failed every run) - which
    is the same class of timing-dependent assertion this whole fix exists to remove.

    What IS guaranteed: a row that never ran is never reported as a failure. So every reported reason
    must be the real refusal, never a CancelledError leaking through `.result()`.
    """
    from google.genai import errors

    import app.services.summarize_engine as se
    from app.worker import tasks as tasks_mod

    def fake(pdf_path, row, model=None, prompt=None, standalone_studies=None, **_kw):
        raise errors.ClientError(429, {"error": {"code": 429, "message": "rate limited, retry"}})

    class _FakeQueue:
        def enqueue_in(self, td, fn, arg, job_timeout=None, on_stopped=None, on_failure=None):
            return type("_J", (), {"id": "rq-resume-1"})()

    monkeypatch.setattr(se, "summarize_row", fake)
    monkeypatch.setattr(tasks_mod, "queue_for", lambda kind, user_id=None: _FakeQueue())
    monkeypatch.setattr(get_settings(), "summarize_pause_after", 99)
    monkeypatch.setattr(get_settings(), "summarize_giveup_after_failures", 3)
    monkeypatch.setattr(get_settings(), "pipeline_workers", lanes)

    _doc_id, job_id = _doc_with_summarize_rows(30)
    summarize_document(job_id)

    with get_sessionmaker()() as session:
        job = session.get(Job, job_id)
        assert job.state == "needs_attention"
        rows = (job.attention or {}).get("rows") or []
        assert rows, "no rows reported at all - real refusals must still reach the reviewer"
        leaked = [r for r in rows if "busy" not in (r.get("reason") or "")]
        assert not leaked, (
            f"{len(leaked)} of {len(rows)} reported rows carry a reason that is not the model's "
            f"refusal - a skipped row is being reported as a failure: {leaked[:2]}"
        )


# --- the embedded records-review tag: which evaluation hosts it (#159) --------------------------
#
# The seeding is where this feature is decided. `summarize_engine` only renders what it is handed,
# so if the wrong row is chosen the sentence is still well-formed and still wrong - it would tell a
# reader that pages belong to a document they do not. These pin the discriminator.


def _rows_for_embedded_review(spec) -> str:
    """A document whose rows are `spec` = [(idx, start, end, category, title, include), ...]."""
    doc_id = _make_user_and_doc(page_count=max(r[2] for r in spec))
    with get_sessionmaker()() as session:
        for idx, start, end, category, title, include in spec:
            session.add(
                ReviewRow(
                    document_id=doc_id,
                    idx=idx,
                    start=start,
                    end=end,
                    category=category,
                    title=title,
                    date="-",
                    injury_date="-",
                    flag="-",
                    include=include,
                )
            )
        session.commit()
    return doc_id


def _seed(doc_id, rows):
    from app.worker.tasks import _seed_embedded_review_pages

    with get_sessionmaker()() as session:
        _seed_embedded_review_pages(session, doc_id, rows)
    return rows


def test_an_excluded_review_is_attached_to_the_evaluation_it_follows():
    """WHEN an excluded records-review row follows a delivered evaluation, THE SYSTEM SHALL seed its
    pages onto that evaluation. This is the shape the senior reviewer described - a review embedded
    in a medico-legal evaluation."""
    doc_id = _rows_for_embedded_review(
        [
            (0, 10, 15, "12", "Supplemental Internal Medicine Panel QME", True),
            (1, 16, 28, "100", "Review of Medical Records", False),
        ]
    )
    rows = _seed(doc_id, [{"start": 10, "end": 15}])
    assert rows[0]["embedded_review_pages"] == list(range(16, 29))


def test_the_walk_back_skips_the_reviews_own_excluded_cover_letter():
    """A records review routinely arrives behind its own cover letter, also excluded. Stopping at the
    first PRECEDING row rather than the first preceding DELIVERED one would find that cover letter,
    which has no summary to carry a tag, and the review would go unannounced."""
    doc_id = _rows_for_embedded_review(
        [
            (0, 37, 44, "13", "Gastroenterology Consultation - Panel QME", True),
            (1, 45, 45, "100", "Review of Medical Records Cover Letter", False),
            (2, 46, 65, "100", "Review of Medical Records", False),
        ]
    )
    rows = _seed(doc_id, [{"start": 37, "end": 44}])
    # Both excluded rows match the title pattern, so the evaluation is told about the whole block.
    assert rows[0]["embedded_review_pages"] == list(range(45, 66))


def test_a_standalone_excerpt_after_a_non_evaluation_is_not_attached():
    """Measured on the box: a 30-page subpoenaed records excerpt sits in a block of legal paperwork
    whose nearest delivered neighbour is an unrelated office visit. Hanging a note about those pages
    off that visit's summary would tell the reader something untrue about the visit."""
    doc_id = _rows_for_embedded_review(
        [
            (0, 100, 100, "1", "Office Visit", True),
            (1, 101, 101, "100", "Medical Records Invoice", False),
            (2, 102, 132, "100", "Medical Records Excerpt", False),
        ]
    )
    rows = _seed(doc_id, [{"start": 100, "end": 100}])
    assert rows[0]["embedded_review_pages"] == []


def test_a_delivered_records_excerpt_is_never_treated_as_an_embedded_review():
    """ "Medical Record Excerpt - MRI of Right Knee" reaches category 3 and IS summarized. Only
    EXCLUDED rows are candidates, which is what keeps a title pattern away from the documents that
    share its wording and are genuinely delivered."""
    doc_id = _rows_for_embedded_review(
        [
            (0, 10, 15, "13", "Panel QME Report", True),
            (1, 16, 16, "3", "Medical Record Excerpt - MRI of Right Knee", True),
        ]
    )
    rows = _seed(doc_id, [{"start": 10, "end": 15}, {"start": 16, "end": 16}])
    assert rows[0]["embedded_review_pages"] == []
    assert rows[1]["embedded_review_pages"] == []


def test_a_document_with_no_embedded_review_seeds_every_row_empty():
    """The common case. Every row must get the key so summarize_engine never sees a missing one."""
    doc_id = _rows_for_embedded_review(
        [
            (0, 1, 2, "1", "Progress Report", True),
            (1, 3, 4, "100", "Routing Slip", False),
        ]
    )
    rows = _seed(doc_id, [{"start": 1, "end": 2}])
    assert rows[0]["embedded_review_pages"] == []


def _set_document_status(doc_id, status: str) -> None:
    with get_sessionmaker()() as session:
        session.get(Document, doc_id).status = status
        session.commit()


def _document_status(doc_id) -> str:
    with get_sessionmaker()() as session:
        return session.get(Document, doc_id).status


def test_enqueuing_a_dedup_does_not_move_a_finished_record_back_to_reviewing():
    """DEMONSTRATES the bug. The Duplicates tab lives in step 2 and the stepper lets a reviewer
    return there from step 3, so "Re-check duplicates" on a summarized record used to rewrite
    document.status to "reviewing" - the badge changed, the record moved between filter tabs on the
    landing page, and the workbench stopped opening on Summaries."""
    doc_id = _make_user_and_doc(page_count=2)
    _set_document_status(doc_id, "done")

    with get_sessionmaker()() as session:
        jobs.create_job(session, doc_id, "dedup", model="m", prompt_version="1")

    assert _document_status(doc_id) == "done"


def test_enqueuing_a_dedup_does_not_bury_a_needs_attention_result():
    """The costlier half of the same bug: `needs_attention` names the sub-documents that could not
    be summarized, and GET /status returns only the NEWEST job - which after a dedup carries no
    `attention`. Losing the status made that list unreachable rather than merely mislabelled."""
    doc_id = _make_user_and_doc(page_count=2)
    _set_document_status(doc_id, "needs_attention")

    with get_sessionmaker()() as session:
        jobs.create_job(session, doc_id, "dedup", model="m", prompt_version="1")

    assert _document_status(doc_id) == "needs_attention"


def test_a_completed_dedup_leaves_the_document_status_alone(monkeypatch):
    """The enqueue guard is only half of it: STATUS_ON_DONE["dedup"] used to be "reviewing" too, so
    a run that STARTED correctly still knocked the record back when it finished."""
    doc_id = _make_user_and_doc(page_count=2)
    same = "alpha beta gamma delta epsilon zeta eta theta"
    job_id = _dedup_rows(
        doc_id,
        [(1, 1, True, False, 3, same), (2, 2, True, False, 3, same)],
    )
    _set_document_status(doc_id, "done")

    dedup_document(job_id)

    with get_sessionmaker()() as session:
        assert session.get(Job, job_id).state == "done"
    assert _document_status(doc_id) == "done"


def test_a_failed_dedup_leaves_a_summarized_record_summarized(monkeypatch):
    """DEMONSTRATES the bug. `_run`'s generic handler wrote document.status = "error" for every job
    kind, so an advisory duplicate check dying reported the whole record as Failed - while
    segmentation, the reviewer's corrections and every stored summary were intact and exportable.
    The banner it produced invites the reviewer to "start again", which re-runs identification and
    deletes review_rows."""
    doc_id = _make_user_and_doc(page_count=2)
    same = "alpha beta gamma delta epsilon zeta eta theta"
    job_id = _dedup_rows(
        doc_id,
        [(1, 1, True, False, 3, same), (2, 2, True, False, 3, same)],
    )
    _set_document_status(doc_id, "done")

    def boom(*a, **k):
        raise RuntimeError("clustering blew up")

    monkeypatch.setattr("app.services.dedup.cluster_rows", boom)

    dedup_document(job_id)

    with get_sessionmaker()() as session:
        job = session.get(Job, job_id)
        assert job.state == "error"  # the JOB still records the failure...
        assert job.error
    assert _document_status(doc_id) == "done"  # ...but the RECORD is untouched


# The counterpart - a failed SUMMARIZE must still mark the document "error" - is already pinned by
# test_run_marks_error_with_a_friendly_message above, which creates a summarize job (so the document
# is "summarizing") and asserts the error status. That test is what stops this guard being widened
# into "a failed job never touches the document".
def _store_page_text(doc_id, page: int, text: str, ok: bool = True) -> None:
    with get_sessionmaker()() as session:
        session.add(
            PageText(document_id=doc_id, page=page, text=text, extract_ok=ok, char_count=len(text))
        )
        session.commit()


def test_summarize_serves_a_row_from_the_page_text_store(monkeypatch):
    """DEMONSTRATES the bug: on origin/main `source_text` is empty here and summarize_row re-OCRs.

    Summarize was the one stage of the four the page-text store exists for that still re-extracted
    from the PDF - segmentation, classify and dedup all read it. `source_text` is written only by the
    DUPLICATE CHECK, so a record summarized without running one first paid a SECOND full OCR pass
    over pages already stored. That is the normal path, not an edge case (issue #125).
    """
    import app.services.summarize_engine as se

    seen = {}

    def fake(pdf_path, row, *a, **k):
        seen[int(row["start"])] = row.get("source_text")
        return _ok_output(row)

    monkeypatch.setattr(se, "summarize_row", fake)
    doc_id, job_id = _doc_with_summarize_rows(2)
    _store_page_text(doc_id, 1, "stored page one")
    _store_page_text(doc_id, 2, "stored page two")

    summarize_document(job_id)

    assert seen[1] == "stored page one"
    assert seen[2] == "stored page two"


def test_a_row_the_store_only_partly_covers_still_re_extracts(monkeypatch):
    """GUARDS the conservative half, and it is the one that matters: partial cover must NOT be
    served, or a row would be summarized from SOME of its pages with nothing saying so. A row with
    an errored page re-extracts too, which preserves the retry that turns a transient Tesseract
    timeout into a readable page."""
    import app.services.summarize_engine as se

    seen = {}

    def fake(pdf_path, row, *a, **k):
        seen[int(row["start"])] = row.get("source_text")
        return _ok_output(row)

    monkeypatch.setattr(se, "summarize_row", fake)
    doc_id = _make_user_and_doc(page_count=4)
    with get_sessionmaker()() as session:
        for idx, (start, end) in enumerate([(1, 2), (3, 4)]):
            session.add(
                ReviewRow(
                    document_id=doc_id,
                    idx=idx,
                    start=start,
                    end=end,
                    category="1",
                    title="A",
                    date="-",
                    injury_date="-",
                    flag="-",
                    include=True,
                )
            )
        session.commit()
        job_id = jobs.create_job(session, doc_id, "summarize", model="m", prompt_version="1").id

    _store_page_text(doc_id, 1, "one")  # row 1-2: page 2 missing entirely
    _store_page_text(doc_id, 3, "three")
    _store_page_text(doc_id, 4, "", ok=False)  # row 3-4: page 4 errored

    summarize_document(job_id)

    assert not seen[1], "partial cover must fall through to a full extraction"
    assert not seen[3], "an errored page must fall through, so the retry still happens"


def test_a_deposition_row_is_not_served_from_the_store(monkeypatch):
    """GUARDS the carve-out. summarize_row re-reads category 9 through the MARKING extractor, because
    a transcript model handed concatenated text cannot see where a page ends - and the store holds
    unmarked text. It ignores `source_text` for 9 anyway; not seeding it avoids carrying a large
    string that would be dropped."""
    import app.services.summarize_engine as se

    seen = {}

    def fake(pdf_path, row, *a, **k):
        seen[int(row["start"])] = row.get("source_text")
        return _ok_output(row)

    monkeypatch.setattr(se, "summarize_row", fake)
    doc_id, job_id = _doc_with_summarize_rows(1, category="9")
    _store_page_text(doc_id, 1, "stored page one")

    summarize_document(job_id)

    assert not seen[1]


def test_a_finished_job_records_the_progress_it_actually_made():
    """WHEN a stage reports its last item and then its completion back to back, THE SYSTEM SHALL
    persist the completion.

    Every stage ends `report(stage, i, total)` for the last item followed immediately by
    `report(stage, total, total)`. Both are the same stage and they are microseconds apart, so the
    same-stage rate limit dropped the second one every time, and nothing wrote it afterwards: the
    success path sets `state = "done"` without touching `current`, unlike `mark_terminal`, which
    takes an explicit `done=`.

    The finished job then keeps a permanent record of having processed fewer items than it had.
    Measured on the box 2026-08-28 across every completed job: dedup 30 of 57 (52.6%), segment 7 of
    68, gaps of 1 to 14 - and "83/89 done" reads as six sub-documents skipped, which never happened.

    No sleep and no clock control: the point is precisely that these two calls are adjacent, so the
    test reproduces the bug by BEING fast rather than by simulating it.
    """
    doc_id = _make_user_and_doc()
    with get_sessionmaker()() as session:
        job_id = jobs.create_job(session, doc_id, "dedup", model="m", prompt_version="1").id

    def work(session, job, report):
        for i in range(4):
            report("deduping", i, 4)
        report("deduping", 4, 4)

    _run(job_id, work)

    with get_sessionmaker()() as session:
        job = session.get(Job, job_id)
        assert job.state == "done"
        assert (job.current, job.total) == (4, 4)


def test_intermediate_ticks_are_still_rate_limited():
    """The exemption is for the COMPLETING write only. Per-row ticks still coalesce, or a long
    record's progress writes contend with the job's own inserts - which is what the throttle is
    for. Asserted on the stored value rather than on a write count, because the number of writes is
    a timing property the test cannot promise.
    """
    doc_id = _make_user_and_doc()
    with get_sessionmaker()() as session:
        job_id = jobs.create_job(session, doc_id, "segment", model="m", prompt_version="1").id

    def work(session, job, report):
        report("segmenting", 0, 100)  # stage change -> always written
        for i in range(1, 40):
            report("segmenting", i, 100)  # same stage, sub-second -> coalesced away

    _run(job_id, work)

    with get_sessionmaker()() as session:
        # Still the stage-change write: none of the 39 same-stage ticks reached the total, so none
        # of them was exempt and the throttle held.
        assert session.get(Job, job_id).current == 0


def test_the_completing_write_lands_for_a_stage_that_is_not_the_last():
    """A job with several stages completes each of them, and each completion is the number the UI
    shows while the NEXT stage has not started yet. Pinned on the middle stage so the fix cannot be
    narrowed to "whatever the job finished on"."""
    doc_id = _make_user_and_doc()
    with get_sessionmaker()() as session:
        job_id = jobs.create_job(session, doc_id, "segment", model="m", prompt_version="1").id

    seen = []

    def work(session, job, report):
        report("ocr", 0, 3)
        report("ocr", 2, 3)
        report("ocr", 3, 3)
        with get_sessionmaker()() as probe:  # what a poller would read between the two stages
            row = probe.get(Job, job_id)
            seen.append((row.stage, row.current, row.total))
        report("injury-dates", 0, 3)

    _run(job_id, work)

    assert seen == [("ocr", 3, 3)]


# #217: a re-segment deletes every ReviewRow, so it replaces every boundary edit and every category
# correction on that document. The reviewer IS warned before it runs, so these are not about consent
# - they are about there being a RECORD afterwards. The corrections are the only classification
# ground truth this project has, and without a trail a measurement cannot tell a document that never
# had corrections from one whose corrections were destroyed.
class TestSegmentRowsReplacedIsRecorded:
    @staticmethod
    def _row(start, category, end=None):
        return {
            "start": start,
            "end": end or start,
            "category": category,
            "title": "A",
            "date": "-",
            "injury_date": "-",
            "flag": "-",
            "suggest_merge": False,
        }

    def _segment(self, monkeypatch, doc_id, rows, requested_by=None):
        """Run one segmentation generation producing `rows`, with OCR and the model stubbed out."""
        import app.services.page_text as page_text_mod
        import app.services.segment_engine as se

        monkeypatch.setattr(page_text_mod, "populate_document", lambda *a, **k: 0)
        monkeypatch.setattr(
            se,
            "run_segmentation",
            lambda pdf_path, total_pages, progress=None, page_text_fn=None: rows,
        )
        with get_sessionmaker()() as session:
            job_id = jobs.create_job(
                session, doc_id, "segment", model="m", prompt_version="1", requested_by=requested_by
            ).id
        segment_document(job_id)
        return job_id

    @staticmethod
    def _events(doc_id):
        from app.models import AuditLog

        with get_sessionmaker()() as session:
            return session.scalars(
                select(AuditLog)
                .where(AuditLog.document_id == doc_id, AuditLog.action == "segment.rows_replaced")
                .order_by(AuditLog.id)
            ).all()

    def test_a_first_segment_records_nothing_because_it_replaces_nothing(self, monkeypatch):
        doc_id = _make_user_and_doc(page_count=2)
        self._segment(monkeypatch, doc_id, [self._row(1, "1"), self._row(2, "100")])
        assert self._events(doc_id) == []

    def test_a_re_segment_records_the_corrections_it_destroyed(self, monkeypatch):
        doc_id = _make_user_and_doc(page_count=3)
        self._segment(
            monkeypatch, doc_id, [self._row(1, "1"), self._row(2, "100"), self._row(3, "100")]
        )

        # The reviewer acts: re-classifies page 2, and merges pages 2-3 into one document. Both are
        # corrections and they are counted separately, because a moved boundary is not a category
        # choice - #136 showed one page of boundary can decide a whole document.
        with get_sessionmaker()() as session:
            rows = session.scalars(
                select(ReviewRow).where(ReviewRow.document_id == doc_id).order_by(ReviewRow.idx)
            ).all()
            rows[1].category = "13"  # same span, different category -> recategorized
            rows[2].end = 3
            rows[2].start = 3
            rows[2].category = "100"
            session.delete(rows[0])
            session.add(
                ReviewRow(
                    document_id=doc_id,
                    idx=99,
                    start=1,
                    end=2,  # a span the model never proposed -> respanned
                    category="1",
                    title="A",
                    date="-",
                    injury_date="-",
                    flag="-",
                    suggest_merge=False,
                    include=True,
                )
            )
            session.commit()

        self._segment(
            monkeypatch, doc_id, [self._row(1, "1"), self._row(2, "1"), self._row(3, "1")]
        )

        events = self._events(doc_id)
        assert len(events) == 1
        assert events[0].detail == "rows 3->0 (recategorized 1, respanned 1)"

    def test_it_records_the_replacement_even_when_nothing_was_corrected(self, monkeypatch):
        # The record is of the row set being replaced, not only of corrections dying. A zero here is
        # the useful answer: it says this document's ground truth was intact when it was discarded.
        doc_id = _make_user_and_doc(page_count=2)
        rows = [self._row(1, "1"), self._row(2, "100")]
        self._segment(monkeypatch, doc_id, rows)
        self._segment(monkeypatch, doc_id, rows)

        events = self._events(doc_id)
        assert len(events) == 1
        assert events[0].detail == "rows 2->0 (recategorized 0, respanned 0)"

    def test_an_admin_re_segmenting_someone_elses_record_is_recorded_as_the_admin(
        self, monkeypatch
    ):
        """An admin can open and re-identify another reviewer's record. The rows it destroys are
        that reviewer's corrections, and the trail must say who destroyed them - the admin, not the
        owner whose name used to be written here unconditionally."""
        doc_id = _make_user_and_doc(page_count=2)
        with get_sessionmaker()() as session:
            admin = User(
                email=unique_test_email(),
                name="Admin",
                password=MrrPasswordHelper().hash("Str0ng#pw1"),
                active=True,
                is_admin=True,
            )
            session.add(admin)
            session.commit()
            admin_id = admin.id
            owner_id = session.get(Document, doc_id).user_id
        rows = [self._row(1, "1"), self._row(2, "100")]
        self._segment(monkeypatch, doc_id, rows)
        self._segment(monkeypatch, doc_id, rows, requested_by=admin_id)

        event = self._events(doc_id)[0]
        assert event.user_id == admin_id
        assert event.user_id != owner_id

    def test_the_event_is_attributed_to_the_owner_and_carries_no_title(self, monkeypatch):
        doc_id = _make_user_and_doc(page_count=2)
        rows = [self._row(1, "1"), self._row(2, "100")]
        self._segment(monkeypatch, doc_id, rows)
        self._segment(monkeypatch, doc_id, rows)

        with get_sessionmaker()() as session:
            owner_id = session.get(Document, doc_id).user_id
        event = self._events(doc_id)[0]
        # A job with no recorded requester - every job before the column, and the ones the system
        # queues itself - is attributed to the owner, which is what those jobs always were.
        assert event.user_id == owner_id
        # Titles carry physician names and must never reach the audit table.
        assert "A" not in event.detail
        assert len(event.action) <= 32  # AuditLog.action is String(32)


class TestReplacedReviewRowsAreKept:
    """A re-segment copies the reviewer rows it replaces before deleting them, so the corrections
    survive as training data and ground truth instead of only being counted."""

    _row = staticmethod(TestSegmentRowsReplacedIsRecorded._row)

    def _segment(self, monkeypatch, doc_id, rows):
        return TestSegmentRowsReplacedIsRecorded._segment(self, monkeypatch, doc_id, rows)

    @staticmethod
    def _kept(doc_id):
        from app.models import ReplacedReviewRow

        with get_sessionmaker()() as session:
            return session.scalars(
                select(ReplacedReviewRow)
                .where(ReplacedReviewRow.document_id == doc_id)
                .order_by(ReplacedReviewRow.job_id, ReplacedReviewRow.idx)
            ).all()

    def test_a_first_segment_keeps_nothing_because_it_replaces_nothing(self, monkeypatch):
        doc_id = _make_user_and_doc(page_count=2)
        self._segment(monkeypatch, doc_id, [self._row(1, "1"), self._row(2, "100")])
        assert self._kept(doc_id) == []

    def test_a_re_segment_keeps_the_reviewer_rows_exactly_as_they_stood(self, monkeypatch):
        doc_id = _make_user_and_doc(page_count=3)
        self._segment(
            monkeypatch, doc_id, [self._row(1, "1"), self._row(2, "100"), self._row(3, "100")]
        )
        # The reviewer's work: a category correction, a title, a tick, and a merge of pages 2-3.
        with get_sessionmaker()() as session:
            rows = session.scalars(
                select(ReviewRow).where(ReviewRow.document_id == doc_id).order_by(ReviewRow.idx)
            ).all()
            rows[0].category = "13"
            rows[0].title = "Reviewer title"
            rows[1].include = True
            rows[1].end = 3
            session.delete(rows[2])
            session.commit()

        second = self._segment(monkeypatch, doc_id, [self._row(1, "1"), self._row(2, "1", end=3)])

        kept = self._kept(doc_id)
        assert [(r.start, r.end) for r in kept] == [(1, 1), (2, 3)]
        assert [r.category for r in kept] == ["13", "100"]
        assert kept[0].title == "Reviewer title"
        assert kept[1].include is True
        assert {r.job_id for r in kept} == {second}

    def test_each_re_segment_keeps_its_own_generation(self, monkeypatch):
        doc_id = _make_user_and_doc(page_count=2)
        rows = [self._row(1, "1"), self._row(2, "100")]
        self._segment(monkeypatch, doc_id, rows)
        second = self._segment(monkeypatch, doc_id, rows)
        third = self._segment(monkeypatch, doc_id, rows)

        kept = self._kept(doc_id)
        assert len(kept) == 4
        assert [r.job_id for r in kept] == [second, second, third, third]

    def test_a_document_with_kept_rows_can_still_be_deleted(self, monkeypatch):
        from app.models import ReplacedReviewRow

        doc_id = _make_user_and_doc(page_count=2)
        rows = [self._row(1, "1"), self._row(2, "100")]
        self._segment(monkeypatch, doc_id, rows)
        self._segment(monkeypatch, doc_id, rows)
        assert self._kept(doc_id)

        with get_sessionmaker()() as session:
            session.delete(session.get(Document, doc_id))
            session.commit()
            left = session.scalars(
                select(ReplacedReviewRow).where(ReplacedReviewRow.document_id == doc_id)
            ).all()
        assert left == []


class TestLostCorrectionsArithmetic:
    """The pure half of #217. `ReviewRow` starts as a copy of `SegmentRow`, so comparing the two on
    an identical page span is the only way to separate a reviewer's decision from the model's."""

    @staticmethod
    def _call(review, model):
        from app.worker.tasks import _lost_corrections

        return _lost_corrections(review, model)

    def test_same_span_different_category_is_a_recategorization(self):
        got = self._call([(1, 2, "13")], [(1, 2, "100")])
        assert got == {"rows": 1, "recategorized": 1, "respanned": 0}

    def test_a_span_the_model_never_proposed_is_a_respan(self):
        got = self._call([(1, 4, "1")], [(1, 2, "1"), (3, 4, "1")])
        assert got == {"rows": 1, "recategorized": 0, "respanned": 1}

    def test_an_untouched_row_counts_as_neither(self):
        got = self._call([(1, 2, "1"), (3, 3, "100")], [(1, 2, "1"), (3, 3, "100")])
        assert got == {"rows": 2, "recategorized": 0, "respanned": 0}

    def test_with_no_baseline_every_row_reads_as_respanned_which_is_why_the_detail_says_so(self):
        # Nothing to compare against cannot distinguish a correction from the model's own answer, so
        # `_replaced_rows_detail` prints `baseline none` rather than these numbers.
        got = self._call([(1, 2, "1")], [])
        assert got == {"rows": 1, "recategorized": 0, "respanned": 1}

    def test_categories_compare_as_strings_so_an_int_row_is_not_a_false_correction(self):
        got = self._call([(1, 2, 13)], [(1, 2, "13")])
        assert got["recategorized"] == 0

    def test_the_detail_string_hides_counts_it_cannot_stand_behind(self):
        from app.worker.tasks import _replaced_rows_detail

        lost = {"rows": 7, "recategorized": 2, "respanned": 1}
        assert _replaced_rows_detail(lost, had_baseline=True) == (
            "rows 7->0 (recategorized 2, respanned 1)"
        )
        assert _replaced_rows_detail(lost, had_baseline=False) == "rows 7->0 (baseline none)"


# #213: a candidate holding TWO unrelated duplicate pairs. Before `confirm_groups`, the model could
# name one pair and the second vanished with no record anywhere - a silent recall loss, and the one
# failure mode that undoes what keeping `dupe_similarity_override` low was meant to buy.
class TestASecondDuplicateGroupInOneCandidate:
    @staticmethod
    def _seed(doc_id):
        # Four rows sharing a date and title, so the accuracy gate passes on metadata. Two pairs:
        # {0,1} and {2,3}. Enough shared vocabulary that cluster_rows puts all four in one candidate.
        shared = " ".join(f"w{i}" for i in range(40))
        return _dedup_rows(
            doc_id,
            [
                (1, 1, True, False, None, f"{shared} alpha alpha alpha"),
                (2, 2, True, False, None, f"{shared} alpha alpha alpha"),
                (3, 3, True, False, None, f"{shared} omega omega omega"),
                (4, 4, True, False, None, f"{shared} omega omega omega"),
            ],
            dates=["05/08/2022"] * 4,
            titles=["Work Status Report"] * 4,
        )

    def test_both_pairs_are_stored_as_separate_groups(self, monkeypatch):
        doc_id = _make_user_and_doc(page_count=4)
        job_id = self._seed(doc_id)

        # The model names the first two of whatever it is shown - the "picks one pair" answer that
        # used to drop the rest.
        seen = []

        def confirm(members, model=None):
            seen.append(len(members))
            return members[:2]

        monkeypatch.setattr("app.services.dedup.confirm_cluster", confirm)
        dedup_document(job_id)

        rows = _rows_by_idx(doc_id)
        groups = {idx: r.dupe_group for idx, r in rows.items()}
        assert all(g is not None for g in groups.values()), groups
        assert groups[0] == groups[1]
        assert groups[2] == groups[3]
        assert groups[0] != groups[2]  # two distinct groups, not one lumped four
        assert seen[0] == 4
        assert seen[1] == 2  # asked again about the remainder

    def test_a_carved_out_group_carries_its_own_similarity_not_the_candidates(self, monkeypatch):
        # The candidate's similarity is the MINIMUM across all four, dragged down by the pair the
        # model rejected. Storing it on a two-member group reports the divergence of documents that
        # are not in the group.
        doc_id = _make_user_and_doc(page_count=4)
        job_id = self._seed(doc_id)
        monkeypatch.setattr(
            "app.services.dedup.confirm_cluster", lambda members, model=None: members[:2]
        )

        dedup_document(job_id)

        rows = _rows_by_idx(doc_id)
        from app.services.dedup import _min_difflib

        with get_sessionmaker()() as session:
            texts = [
                r.source_text
                for r in session.scalars(
                    select(ReviewRow).where(ReviewRow.document_id == doc_id).order_by(ReviewRow.idx)
                ).all()
            ]
        whole = _min_difflib(texts)
        assert rows[0].dupe_similarity is not None
        assert rows[0].dupe_similarity > whole  # its own pair scores better than the candidate
        assert rows[0].dupe_similarity == rows[1].dupe_similarity

    def test_an_untouched_candidate_is_unchanged(self, monkeypatch):
        # The common case must not move: when the model confirms every member, one group is stored
        # and it keeps the candidate's own similarity.
        doc_id = _make_user_and_doc(page_count=4)
        job_id = self._seed(doc_id)
        monkeypatch.setattr(
            "app.services.dedup.confirm_cluster", lambda members, model=None: members
        )

        dedup_document(job_id)

        rows = _rows_by_idx(doc_id)
        assert len({r.dupe_group for r in rows.values()}) == 1
        assert all(r.dupe_group is not None for r in rows.values())


def test_a_row_reusing_the_duplicate_checks_text_still_names_its_unreadable_pages(monkeypatch):
    """GUARDS the whole of #236, through the REAL engine rather than a stub of it.

    #236 reasoned that a row reusing dedup's `review_rows.source_text` can never name the pages lost
    while that text was produced: `summarize_row` only overrides `unreadable_pages` from a fresh
    extraction, and a reusing row performs none. The conclusion was that the fact would have to be
    persisted per row when dedup writes the text.

    It does not, because the fact is already persisted per PAGE. Three hops, each in a different
    module, and no test crossed all three until this one:

      1. dedup reads through `page_text.get_row_text_with_report`, which STORES what it extracted
         including failures as `extract_ok=False` - even on an empty store, so it does not depend on
         `populate_document` having run (pinned in test_page_text.py);
      2. `summarize_document` seeds every row's `unreadable_pages` from `page_texts.extract_ok`
         BEFORE the reuse loop, so a row that already carries `source_text` keeps its seed;
      3. `summarize_row` uses that seed when it does not re-extract (pinned in
         test_summarize_engine.py).

    `extract_pages_with_report` is `_boom` here, so the assertion below is only reachable without a
    single fresh extraction - which is what makes this the reuse case and not a re-read in disguise.
    """
    import app.services.summarize_engine as se
    from app.models import PageText

    def boom(*_a, **_kw):
        raise AssertionError("re-extracted, so this is not the reuse path #236 is about")

    monkeypatch.setattr(se, "extract_pages_with_report", boom)
    monkeypatch.setattr(
        se,
        "_generate",
        lambda model, system_msg, user_text, temperature, max_output_tokens=None: (
            "Progress Note - Dr Smith" if system_msg == se.TITLE_PROMPT else "Summary body",
            False,
        ),
    )
    monkeypatch.setattr(se, "verify_summary", lambda *a, **k: {"fixed_text": "", "issues": []})

    doc_id, job_id = _doc_with_summarize_rows(1)  # one row, pages 1-1
    with get_sessionmaker()() as session:
        # The state dedup leaves behind: the row's text, and page 1 recorded as a failed read.
        # Text is present, so nothing re-extracts; the page store is the only record of the loss.
        row = session.scalars(select(ReviewRow).where(ReviewRow.document_id == doc_id)).one()
        row.source_text = "what dedup managed to read"
        session.add(PageText(document_id=doc_id, page=1, text="", extract_ok=False, char_count=0))
        session.commit()

    summarize_document(job_id)

    with get_sessionmaker()() as session:
        summary = session.scalars(select(Summary).where(Summary.document_id == doc_id)).one()
        assert summary.unreadable is True
        assert "1" in summary.text, (
            "the delivered summary must name the page lost while dedup produced its text"
        )
        assert "unintelligible" in summary.text.lower(), (
            "and must say that page was unreadable, rather than omitting it silently"
        )


def _near_copy_pair(doc_id):
    """Two rows of one date and title, 0.93 alike: below `dupe_model_override`, so the model is
    asked, and near-identical."""
    note = " ".join(
        f"visit finding{i} lumbar tenderness grade{i} plan therapy week{i}" for i in range(40)
    )
    fax = " ".join(
        f"fax header line{i} sent from office{i} to clinic{i} page {i}" for i in range(2)
    )
    return _dedup_rows(
        doc_id,
        [(1, 2, True, False, None, note), (3, 4, True, False, None, f"{fax} {note}")],
        dates=["05/08/2022", "05/08/2022"],
        titles=["Progress Report", "Progress Report"],
    )


def test_dedup_document_shows_a_near_copy_the_model_judged_distinct(monkeypatch, caplog):
    """WHEN `dupe_show_near_copies` is on and the model judges a near-identical same-date,
    same-category pair distinct, THE SYSTEM SHALL still store it as a group for the reviewer."""
    monkeypatch.setattr(get_settings(), "dupe_show_near_copies", True)
    doc_id = _make_user_and_doc(page_count=4)
    job_id = _near_copy_pair(doc_id)
    asked = []
    monkeypatch.setattr(
        "app.services.dedup.confirm_cluster",
        lambda members, model=None: asked.append(len(members)) or [],
    )

    with caplog.at_level("INFO", logger="app.worker.tasks"):
        dedup_document(job_id)

    rows = _rows_by_idx(doc_id)
    assert asked == [2]  # the model was asked and said "distinct"
    assert rows[0].dupe_group is not None
    assert rows[0].dupe_group == rows[1].dupe_group
    assert rows[0].dupe_similarity == rows[1].dupe_similarity
    assert rows[0].dupe_similarity >= 0.90
    assert "near-identical group" in caplog.text


def test_dedup_document_leaves_the_models_distinct_alone_by_default(monkeypatch):
    """GUARD: the setting is off by default, and off means the model's answer stands."""
    assert Settings.model_fields["dupe_show_near_copies"].default is False
    doc_id = _make_user_and_doc(page_count=4)
    job_id = _near_copy_pair(doc_id)
    monkeypatch.setattr("app.services.dedup.confirm_cluster", lambda members, model=None: [])

    dedup_document(job_id)

    assert all(r.dupe_group is None for r in _rows_by_idx(doc_id).values())


def test_segment_document_prefills_only_the_empty_letter_fields(monkeypatch):
    """WHEN identify reads the header, THE SYSTEM SHALL fill a covering-letter field only where it
    is still empty, so a re-identify keeps what the reviewer typed (HEADER_PREFILL_FIELDS)."""
    import app.services.extraction as extraction_mod
    import app.services.page_text as page_text_mod
    import app.services.segment_engine as se

    monkeypatch.setattr(page_text_mod, "populate_document", lambda *a, **k: 0)
    row = {
        "start": 1,
        "end": 2,
        "category": "1",
        "title": "A",
        "date": "-",
        "injury_date": "-",
        "flag": "-",
        "suggest_merge": False,
    }
    monkeypatch.setattr(se, "run_segmentation", lambda *a, **k: [dict(row)])
    monkeypatch.setattr(
        extraction_mod,
        "extract_header",
        lambda pdf_path, pages: {
            "first_name": "A",
            "last_name": "B",
            "dob": "",
            "lawfirm": "",
            "attorney_name": "Found Person",
            "doctor": "Pelton",
            "letter_date": "08/05/2026",
            "pages_received": "2",
        },
    )
    doc_id = _make_user_and_doc(page_count=2)
    with get_sessionmaker()() as session:
        session.get(Document, doc_id).attorney_name = "Typed Person"
        session.commit()
        job_id = jobs.create_job(session, doc_id, "segment", model="m", prompt_version="1").id

    segment_document(job_id)

    with get_sessionmaker()() as session:
        assert session.get(Job, job_id).state == "done"
        document = session.get(Document, doc_id)
        assert document.attorney_name == "Typed Person"
        assert document.doctor == "Pelton"
        assert document.letter_date == "08/05/2026"
        assert document.pages_received == 2
        assert document.patient_first_name == "A"


def test_identify_takes_the_date_of_birth_the_record_prints(monkeypatch):
    """DEMONSTRATES: the record's own labelled date of birth beats the header call's answer.

    The call is shown the first 15 pages. Of the 150 records a reviewer corrected the date of
    birth on by hand, 123 print it only past page 15 and 145 stored a date that is printed nowhere
    in those pages at all - so the call was answering about pages it had not been given.
    """
    import app.services.extraction as extraction_mod
    import app.services.page_text as page_text_mod
    import app.services.segment_engine as se

    monkeypatch.setattr(page_text_mod, "populate_document", lambda *a, **k: 0)
    row = {
        "start": 1,
        "end": 2,
        "category": "1",
        "title": "A",
        "date": "-",
        "injury_date": "-",
        "flag": "-",
        "suggest_merge": False,
    }
    monkeypatch.setattr(se, "run_segmentation", lambda *a, **k: [dict(row)])
    monkeypatch.setattr(
        extraction_mod,
        "extract_header",
        lambda pdf_path, pages: {
            "first_name": "A",
            "last_name": "B",
            "dob": "05/06/1990",
            "lawfirm": "",
        },
    )
    doc_id = _make_user_and_doc(page_count=20)
    with get_sessionmaker()() as session:
        session.add(PageText(document_id=doc_id, page=20, text="DOB: 01/02/1980", char_count=15))
        session.commit()
        job_id = jobs.create_job(session, doc_id, "segment", model="m", prompt_version="1").id

    segment_document(job_id)

    with get_sessionmaker()() as session:
        assert session.get(Job, job_id).state == "done"
        assert session.get(Document, doc_id).patient_dob == "01/02/1980"


def test_identify_stores_no_date_of_birth_when_the_answer_is_not_one(monkeypatch):
    """GUARD: "Not Found" is an answer, not a date of birth, and the box it lands in is read as
    one. With nothing printed and nothing usable answered, the field stays empty."""
    import app.services.extraction as extraction_mod
    import app.services.page_text as page_text_mod
    import app.services.segment_engine as se

    monkeypatch.setattr(page_text_mod, "populate_document", lambda *a, **k: 0)
    row = {
        "start": 1,
        "end": 2,
        "category": "1",
        "title": "A",
        "date": "-",
        "injury_date": "-",
        "flag": "-",
        "suggest_merge": False,
    }
    monkeypatch.setattr(se, "run_segmentation", lambda *a, **k: [dict(row)])
    monkeypatch.setattr(
        extraction_mod,
        "extract_header",
        lambda pdf_path, pages: {
            "first_name": "A",
            "last_name": "B",
            "dob": "Not Found",
            "lawfirm": "",
        },
    )
    doc_id = _make_user_and_doc(page_count=2)
    with get_sessionmaker()() as session:
        job_id = jobs.create_job(session, doc_id, "segment", model="m", prompt_version="1").id

    segment_document(job_id)

    with get_sessionmaker()() as session:
        assert session.get(Document, doc_id).patient_dob == ""


def _identify_reading_the_name(monkeypatch, doc_id: str) -> Document:
    """Identify the record with the header read as first "Read", last "Name"; return the record."""
    import app.services.extraction as extraction_mod
    import app.services.page_text as page_text_mod
    import app.services.segment_engine as se

    monkeypatch.setattr(page_text_mod, "populate_document", lambda *a, **k: 0)
    row = {
        "start": 1,
        "end": 2,
        "category": "1",
        "title": "A",
        "date": "-",
        "injury_date": "-",
        "flag": "-",
        "suggest_merge": False,
    }
    monkeypatch.setattr(se, "run_segmentation", lambda *a, **k: [dict(row)])
    monkeypatch.setattr(
        extraction_mod,
        "extract_header",
        lambda pdf_path, pages: {
            "first_name": "Read",
            "last_name": "Name",
            "dob": "",
            "lawfirm": "Read Firm",
        },
    )
    with get_sessionmaker()() as session:
        job_id = jobs.create_job(session, doc_id, "segment", model="m", prompt_version="1").id
    segment_document(job_id)
    with get_sessionmaker()() as session:
        assert session.get(Job, job_id).state == "done"
        document = session.get(Document, doc_id)
        session.expunge(document)
        return document


def test_identify_keeps_the_name_typed_when_the_files_were_combined(monkeypatch):
    """DEMONSTRATES: a record put together from the files it arrived in keeps the patient's name
    its uploader typed (POST /api/documents/combine); the rest of the header is still read."""
    doc_id = _make_user_and_doc(page_count=2)
    with get_sessionmaker()() as session:
        document = session.get(Document, doc_id)
        document.patient_first_name = "Typed"
        document.patient_last_name = "Uploader"
        document.received_on = datetime.date(2026, 11, 3)
        session.commit()

    document = _identify_reading_the_name(monkeypatch, doc_id)

    assert (document.patient_first_name, document.patient_last_name) == ("Typed", "Uploader")
    assert document.law_firm == "Read Firm"


def test_identify_still_reads_the_name_of_a_record_uploaded_as_one_pdf(monkeypatch):
    """GUARD: a record uploaded as one PDF takes the name the header read, as before."""
    doc_id = _make_user_and_doc(page_count=2)
    with get_sessionmaker()() as session:
        document = session.get(Document, doc_id)
        document.patient_first_name = "Earlier"
        document.patient_last_name = "Value"
        session.commit()

    document = _identify_reading_the_name(monkeypatch, doc_id)

    assert (document.patient_first_name, document.patient_last_name) == ("Read", "Name")
