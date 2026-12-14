"""A QME/AME evaluation's pieces are MERGED into it in the reviewer's copy of the draft
(`evaluation_pieces.auto_merge_evaluation_pieces`, AUTO_MERGE_EVALUATION_PIECES). The senior
reviewer, 2026-12-14: "the QME/AME review of records should always be merged together with the rest
of the report, so yes it can be automatic." The machine's copy (`segment_rows`) keeps every piece,
and the editor is sent them for "Split back" (`evaluation_pieces.merged_evaluation_pieces`).

Synthetic rows only. No model, no OCR.
"""

import uuid
from pathlib import Path

import pytest
from sqlalchemy import select

from app.auth.password import MrrPasswordHelper
from app.config import get_settings
from app.db import get_sessionmaker
from app.models import Document, Job, ReviewRow, SegmentRow, User
from app.services import evaluation_pieces as ep
from app.services import jobs
from tests.conftest import unique_test_email

_PIECE = ep.EVALUATION_PIECE


def _row(start, end, category, piece=False, suggest=None, flag="-", title="-"):
    row = {
        "start": start,
        "end": end,
        "category": category,
        "title": title,
        "date": "03/02/2026",
        "injury_date": "-",
        "flag": flag,
        "suggest_merge": piece if suggest is None else suggest,
        "method": "rules",
    }
    if piece:
        row[_PIECE] = True
    return row


def _spans(rows):
    return [(r["start"], r["end"], r["category"]) for r in rows]


# --- the merge itself ----------------------------------------------------------------------------


def test_an_evaluation_and_its_marked_pieces_become_one_row():
    """DEMONSTRATES the answer: the evaluation's records review joins the report, with no model
    call - the evaluation's category, title, date and start, the last piece's end."""
    rows = [
        _row(1, 2, "1"),
        _row(3, 6, "13", title="PANEL QME REPORT"),
        _row(7, 7, "1", piece=True),
        _row(8, 9, "13", piece=True),
        _row(10, 12, "2", piece=True),
        _row(13, 14, "3"),
    ]
    out, stats = ep.auto_merge_evaluation_pieces(rows)
    assert _spans(out) == [(1, 2, "1"), (3, 12, "13"), (13, 14, "3")]
    assert out[1]["title"] == "PANEL QME REPORT"
    assert stats == {"evaluations": 1, "merged": 3}


def test_the_merged_row_is_flagged_if_any_piece_was_and_carries_no_mark():
    """DEMONSTRATES: a piece's manual-check flag is kept on the merged row; the transient mark is
    not stored anywhere."""
    rows = [_row(1, 4, "13"), _row(5, 5, "1", piece=True, flag="x")]
    out, _ = ep.auto_merge_evaluation_pieces(rows)
    assert out[0]["flag"] == "x"
    assert _PIECE not in out[0]


def test_two_evaluations_are_merged_each_with_its_own_pieces():
    """DEMONSTRATES: a second evaluation after the first's pieces starts its own row."""
    rows = [
        _row(1, 2, "13"),
        _row(3, 3, "1", piece=True),
        _row(4, 5, "12"),
        _row(6, 6, "1", piece=True),
    ]
    out, stats = ep.auto_merge_evaluation_pieces(rows)
    assert _spans(out) == [(1, 3, "13"), (4, 6, "12")]
    assert stats == {"evaluations": 2, "merged": 2}


def test_a_merge_hint_on_the_evaluation_itself_is_kept_and_starts_its_row():
    """GUARD: the evaluation row's own hint is about the row above it; it is kept as it was, and
    the evaluation still takes its pieces."""
    rows = [_row(1, 2, "1"), _row(3, 4, "13", suggest=True), _row(5, 5, "1", piece=True)]
    out, _ = ep.auto_merge_evaluation_pieces(rows)
    assert _spans(out) == [(1, 2, "1"), (3, 5, "13")]
    assert out[1]["suggest_merge"] is True


def test_rows_that_are_not_marked_are_left_alone():
    """GUARD: a verify-pass or visit hint is not a piece; a piece after no evaluation is left; and
    the caller's rows are not changed."""
    rows = [
        _row(1, 4, "13"),
        _row(5, 5, "1", suggest=True),
        _row(6, 6, "1"),
        _row(7, 7, "1", piece=True),
    ]
    before = [dict(r) for r in rows]
    out, stats = ep.auto_merge_evaluation_pieces(rows)
    assert _spans(out) == _spans(rows)
    assert stats == {"evaluations": 0, "merged": 0}
    assert rows == before
    # The mark lives only until the reviewer's copy is written: no row carries it on.
    assert not any(_PIECE in row for row in out)


def test_the_pieces_are_marked_for_the_merge():
    """DEMONSTRATES: segmentation's pass marks each piece both as a suggestion and as a piece."""
    texts = {page: f"Panel QME\nPage {page}\nRecords reviewed." for page in range(1, 9)}
    rows = [_row(1, 4, "13"), _row(5, 5, "1"), _row(6, 8, "2")]
    out, _ = ep.mark_evaluation_pieces(rows, lambda page: texts.get(page, ""))
    assert [(r["suggest_merge"], r.get(_PIECE, False)) for r in out] == [
        (False, False),
        (True, True),
        (True, True),
    ]


# --- what "Split back" restores ------------------------------------------------------------------


def test_split_back_is_offered_for_every_span_the_merge_can_make():
    """DEMONSTRATES: from the machine's pieces (which keep their suggestion, not their mark), the
    evaluation and the suggested rows after it, ending at any of them - so the merged row matches
    whatever else was suggested after its last piece."""
    rows = [
        _row(1, 2, "1"),
        _row(3, 4, "13"),
        _row(5, 5, "1", suggest=True),
        _row(6, 7, "2", suggest=True),
        _row(8, 8, "3"),
    ]
    spans = ep.merged_evaluation_pieces(rows)
    assert sorted(spans) == [(3, 5), (3, 7)]
    assert _spans(spans[(3, 7)]) == [(3, 4, "13"), (5, 5, "1"), (6, 7, "2")]


def test_split_back_starts_at_an_evaluation_with_its_own_hint():
    """GUARD: an evaluation row the verify pass hinted to join the row above still starts a span."""
    rows = [_row(1, 2, "1"), _row(3, 4, "13", suggest=True), _row(5, 5, "1", suggest=True)]
    assert sorted(ep.merged_evaluation_pieces(rows)) == [(3, 5)]


def test_split_back_is_offered_only_after_an_evaluation():
    """GUARD: suggested rows after anything but a 12 or 13 make no span here (the visit merge has
    its own)."""
    rows = [_row(1, 2, "1"), _row(3, 3, "1", suggest=True), _row(4, 4, "100")]
    assert ep.merged_evaluation_pieces(rows) == {}


# --- the setting -----------------------------------------------------------------------------


def test_the_setting_is_on_by_default():
    """DEMONSTRATES: on every box unless turned off (the senior reviewer's answer)."""
    assert get_settings().__class__.model_fields["auto_merge_evaluation_pieces"].default is True


def test_compose_passes_the_setting_on_by_default():
    """GUARD: compose names the setting for every backend container, so ITS default is what a box
    without the line in `.env` runs."""
    compose = (Path(__file__).resolve().parents[2] / "docker-compose.yml").read_text("utf-8")
    assert "AUTO_MERGE_EVALUATION_PIECES: ${AUTO_MERGE_EVALUATION_PIECES:-true}" in compose


def test_segmentation_marks_the_pieces_for_the_merge_alone(monkeypatch):
    """DEMONSTRATES: with the suggestions off and the merge on, the pieces are still found."""
    import app.services.segment_engine as se

    texts = {page: f"Panel QME\nPage {page}\nRecords reviewed." for page in range(1, 6)}
    monkeypatch.setattr(se, "extract_injury_date", lambda *a, **k: "-")
    monkeypatch.setattr(se, "byte_budgeted_windows", lambda *a, **k: [(1, 5)])
    monkeypatch.setattr(se, "_window_rows", lambda *_a: [_row(1, 4, "13"), _row(5, 5, "1")])
    monkeypatch.setattr(se, "_categorize", lambda pdf_path, row, *_a, **_kw: row)
    monkeypatch.setattr(se.get_settings(), "verify_merge", False)
    monkeypatch.setattr(se.get_settings(), "merge_visit_pieces", False)
    monkeypatch.setattr(se.get_settings(), "suggest_evaluation_pieces", False)
    monkeypatch.setattr(se.get_settings(), "auto_merge_evaluation_pieces", True)
    rows = se.run_segmentation(
        "/x.pdf", total_pages=5, page_text_fn=lambda page: texts.get(page, "")
    )
    assert [r.get(_PIECE, False) for r in rows] == [False, True]


# --- where it is applied: the reviewer's copy only ---------------------------------------------


def _make_document(user_id=None, page_count=8) -> str:
    with get_sessionmaker()() as session:
        if user_id is None:
            user = User(
                email=unique_test_email(),
                name="Evaluation merge",
                password=MrrPasswordHelper().hash("Str0ng#pw1"),
                active=True,
            )
            session.add(user)
            session.flush()
            user_id = user.id
        document = Document(
            id=str(uuid.uuid4()),
            user_id=user_id,
            original_filename="synthetic.pdf",
            stored_path="/nonexistent/synthetic.pdf",
            sha256="0" * 64,
            page_count=page_count,
        )
        session.add(document)
        session.commit()
        return document.id


# The draft segmentation hands over: an evaluation with two marked pieces, then a study; two
# same-date visit pieces of one visit after that, for the order of the two merges.
_DRAFT = [
    _row(1, 3, "13", title="PANEL QME REPORT"),
    _row(4, 4, "1", piece=True),
    _row(5, 5, "1", piece=True),
    _row(6, 6, "3", title="X-RAY"),
    _row(7, 7, "1", title="PR-2 PROGRESS REPORT"),
    _row(8, 8, "1", title="PR-2 PROGRESS REPORT"),
]


def _segment(monkeypatch, evaluation, visit=False):
    import app.services.page_text as page_text_mod
    import app.services.segment_engine as se
    from app.worker.tasks import segment_document

    monkeypatch.setattr(page_text_mod, "populate_document", lambda *a, **k: 0)
    monkeypatch.setattr(
        se,
        "run_segmentation",
        lambda pdf_path, total_pages, progress=None, page_text_fn=None: [dict(r) for r in _DRAFT],
    )
    monkeypatch.setattr(get_settings(), "auto_merge_evaluation_pieces", evaluation)
    monkeypatch.setattr(get_settings(), "auto_merge_visit_pieces", visit)
    doc_id = _make_document()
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
        return (
            [(r.start, r.end, r.category) for r in review],
            [(r.start, r.end, r.suggest_merge) for r in segment],
        )


def test_the_reviewers_copy_is_merged_and_the_machines_keeps_every_piece(monkeypatch):
    """DEMONSTRATES: review_rows hold the evaluation as one row; segment_rows keep its pieces,
    each with its suggestion - what "Split back" is rebuilt from."""
    review, segment = _segment(monkeypatch, evaluation=True)
    assert review[:2] == [(1, 5, "13"), (6, 6, "3")]
    assert segment[:4] == [(1, 3, False), (4, 4, True), (5, 5, True), (6, 6, False)]


def test_with_the_setting_off_the_pieces_stay_rows_of_their_own(monkeypatch):
    """GUARD: off, the reviewer gets the pieces as suggestions, as before."""
    review, segment = _segment(monkeypatch, evaluation=False)
    assert [r[:2] for r in review] == [r[:2] for r in segment]


def test_the_evaluation_is_merged_before_the_visit_pieces(monkeypatch):
    """GUARD: with both automatic merges on, the evaluation takes its pieces and the visit merge
    then joins the visit pieces after it, as it would alone."""
    review, _ = _segment(monkeypatch, evaluation=True, visit=True)
    assert review == [(1, 5, "13"), (6, 6, "3"), (7, 8, "1")]


def test_a_visit_right_after_the_evaluation_is_not_taken_into_it(monkeypatch):
    """GUARD the order: the evaluation takes its pieces first, so a same-date visit right after its
    last piece stays a visit; merged the other way round, the visit merge would join that piece and
    the visit, and the evaluation would then take the visit too."""
    from app.worker.tasks import _reviewer_rows

    monkeypatch.setattr(get_settings(), "auto_merge_evaluation_pieces", True)
    monkeypatch.setattr(get_settings(), "auto_merge_visit_pieces", True)
    rows = [
        _row(1, 3, "13", title="PANEL QME REPORT"),
        _row(4, 4, "1", piece=True, title="PR-2 PROGRESS REPORT"),
        _row(5, 5, "1", title="PR-2 PROGRESS REPORT"),
    ]
    assert _spans(_reviewer_rows(rows)) == [(1, 4, "13"), (5, 5, "1")]


# --- what the editor is sent -----------------------------------------------------------------


@pytest.fixture
async def authed(client, seeded_user):
    email, password = seeded_user
    resp = await client.post("/api/auth/login", data={"username": email, "password": password})
    assert resp.status_code == 204
    with get_sessionmaker()() as session:
        return client, session.scalar(select(User.id).where(User.email == email))


def _seed_draft(user_id, review_spans):
    """A document of ``user_id`` with a done segment job holding `_DRAFT`'s pieces (each piece's
    suggestion kept, its mark not - as `segment_rows` store them), and review rows over
    ``review_spans``."""
    doc_id = _make_document(user_id)
    with get_sessionmaker()() as session:
        job = Job(document_id=doc_id, kind="segment", state="done", model="m", prompt_version="v")
        session.add(job)
        session.flush()
        for idx, row in enumerate(_DRAFT):
            fields = {
                k: row[k]
                for k in ("start", "end", "category", "title", "date", "method", "suggest_merge")
            }
            session.add(SegmentRow(job_id=job.id, idx=idx, **fields))
        for idx, (start, end, category) in enumerate(review_spans):
            session.add(
                ReviewRow(document_id=doc_id, idx=idx, start=start, end=end, category=category)
            )
        session.commit()
    return doc_id


async def test_a_merged_evaluation_carries_its_pieces_for_split_back(authed, monkeypatch):
    """DEMONSTRATES: the editor gets the pieces of the evaluation row the automatic merge made."""
    client, user_id = authed
    monkeypatch.setattr(get_settings(), "auto_merge_evaluation_pieces", True)
    monkeypatch.setattr(get_settings(), "auto_merge_visit_pieces", False)
    doc_id = _seed_draft(user_id, [(1, 5, "13"), (6, 6, "3"), (7, 7, "1"), (8, 8, "1")])
    rows = (await client.get(f"/api/documents/{doc_id}")).json()["rows"]
    pieces = rows[0]["merged_pieces"]
    assert [(p["start"], p["end"], p["category"]) for p in pieces] == [
        (1, 3, "13"),
        (4, 4, "1"),
        (5, 5, "1"),
    ]
    assert all(p["include"] is True for p in pieces)
    assert not any("merged_pieces" in row for row in rows[1:])


async def test_no_evaluation_pieces_are_sent_with_the_setting_off(authed, monkeypatch):
    """GUARD: off, a row the reviewer merged by hand is just a row."""
    client, user_id = authed
    monkeypatch.setattr(get_settings(), "auto_merge_evaluation_pieces", False)
    monkeypatch.setattr(get_settings(), "auto_merge_visit_pieces", False)
    doc_id = _seed_draft(user_id, [(1, 5, "13"), (6, 6, "3"), (7, 7, "1"), (8, 8, "1")])
    rows = (await client.get(f"/api/documents/{doc_id}")).json()["rows"]
    assert not any("merged_pieces" in row for row in rows)


async def test_no_evaluation_pieces_are_sent_with_only_the_visit_merge_on(authed, monkeypatch):
    """GUARD: the visit merge's own setting does not bring the evaluation's Split back with it."""
    client, user_id = authed
    monkeypatch.setattr(get_settings(), "auto_merge_evaluation_pieces", False)
    monkeypatch.setattr(get_settings(), "auto_merge_visit_pieces", True)
    doc_id = _seed_draft(user_id, [(1, 5, "13"), (6, 6, "3"), (7, 7, "1"), (8, 8, "1")])
    rows = (await client.get(f"/api/documents/{doc_id}")).json()["rows"]
    assert "merged_pieces" not in rows[0]


async def test_an_evaluation_the_reviewer_re_spanned_offers_no_split_back(authed, monkeypatch):
    """GUARD: once the reviewer changes the merged row's pages, there is nothing to split back."""
    client, user_id = authed
    monkeypatch.setattr(get_settings(), "auto_merge_evaluation_pieces", True)
    doc_id = _seed_draft(user_id, [(1, 6, "13"), (7, 7, "1"), (8, 8, "1")])
    rows = (await client.get(f"/api/documents/{doc_id}")).json()["rows"]
    assert not any("merged_pieces" in row for row in rows)
