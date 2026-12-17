"""One visit's pieces merged into one draft row before review (`visit_merge`, MERGE_VISIT_PIECES).

The reviewers' answer of 2026-10-28: "for visits you can always merge them if it's from the same
doctor ... if there is an RFA (category 10) or a Work Status from the same doctor and the same date,
you can also merge them with the PR-2/Visit ... Diagnostics are always separate."

Synthetic rows only. The model is a stub, and so is the page renderer, so no PDF is read.
"""

import logging
from types import SimpleNamespace

import pytest

from app.config import get_settings
from app.services import visit_merge
from app.services.llm import ImagePart, TextPart
from app.worker.failures import JobCancelled

_DATE = "02/04/2026"


def _row(start, end, category="1", title="PR-2 PROGRESS REPORT", date=_DATE, flag="-", **over):
    return {
        "start": start,
        "end": end,
        "category": category,
        "title": title,
        "date": date,
        "injury_date": "-",
        "flag": flag,
        "method": "rule",
        **over,
    }


_PR2 = _row(1, 2)
_PR2_PAGE = _row(3, 3)
_RFA = _row(3, 3, "10", "REQUEST FOR AUTHORIZATION")
_ORDERS = _row(3, 3, "10", "ORDERS")
_SLIP_100 = _row(3, 3, "100", "WORK STATUS REPORT")
_THERAPY = _row(1, 1, "5", "CHIROPRACTIC TREATMENT NOTE")
_THERAPY_2 = _row(2, 2, "5", "CHIROPRACTIC TREATMENT NOTE")
_STUDY = _row(3, 3, "3", "X-RAY OF THE LUMBAR SPINE")
_LAB = _row(3, 3, "14", "LABORATORY REPORT")


@pytest.mark.parametrize(
    ("prev", "row"),
    [
        (_PR2, _PR2_PAGE),  # one PR-2 cut in two
        (_THERAPY, _THERAPY_2),  # one therapy visit cut in two
        (_PR2, _RFA),  # the visit's RFA
        (_PR2, _SLIP_100),  # the visit's work status, whatever its category
        (_THERAPY, _row(2, 2, "1", "WORK STATUS")),  # a work status filed 1 joins a therapy visit
    ],
    ids=["pr2+pr2", "5+5", "pr2+rfa", "pr2+work status", "5+work status"],
)
def test_a_same_date_visit_pair_is_a_candidate(prev, row):
    """DEMONSTRATES which boundaries are asked about: two visit documents of one category, or a
    visit and the RFA or work status that joins it, on one date."""
    assert visit_merge.candidate_indices([prev, row]) == [1]


@pytest.mark.parametrize(
    ("prev", "row"),
    [
        (_PR2, _STUDY),  # "Diagnostics are always separate"
        (_row(1, 1, "3", "MRI"), _row(2, 2, "3", "MRI")),  # two studies
        (_row(1, 1, "3", "WORK STATUS"), _PR2_PAGE),  # a study never joins, whatever its title
        (_PR2, _row(3, 3, date="03/11/2026")),  # another date
        (_row(1, 2, date="-"), _row(3, 3, date="-")),  # no date to share
        (_PR2, _ORDERS),  # orders share category 10 but were not in the answer
        (_PR2, _LAB),  # a lab is folded by date at export, not here
        (_PR2, _row(3, 3, "5", "ACUPUNCTURE NOTE")),  # category 1 beside category 5: not measured
        (_row(1, 1, "100", "WORK STATUS"), _SLIP_100),  # no visit in the pair
        (_row(1, 1, "10", "REQUEST FOR AUTHORIZATION"), _RFA),  # RFAs alone are not a visit
    ],
    ids=[
        "visit+study",
        "study+study",
        "study titled work status",
        "another date",
        "undated",
        "orders",
        "lab",
        "1+5",
        "slips alone",
        "rfas alone",
    ],
)
def test_a_pair_that_is_not_one_visit_is_never_asked_about(prev, row):
    """GUARD: no call, so no merge, for a pair the answer does not cover."""
    assert visit_merge.candidate_indices([prev, row]) == []


def _answering(*starts):
    """A `_same_author` stand-in that says YES for exactly the rows starting at ``starts``."""
    asked = []

    def _same(_pdf, _prev, row):
        asked.append(row["start"])
        return row["start"] in starts

    return _same, asked


def test_a_confirmed_pair_becomes_one_row_with_the_visits_identity(monkeypatch):
    """DEMONSTRATES the merge: the visit's category, title and classification, the first piece's
    start, the second's end, and a review flag carried over."""
    same, _ = _answering(3)
    monkeypatch.setattr(visit_merge, "_same_author", same)
    rows = [_PR2, _row(3, 3, "100", "WORK STATUS REPORT", flag="x", method="llm-disagree")]

    out, stats = visit_merge.merge_visit_pieces("/x.pdf", rows)

    assert stats == {"candidates": 1, "merged": 1}
    assert len(out) == 1
    merged = out[0]
    assert (merged["start"], merged["end"]) == (1, 3)
    assert (merged["category"], merged["title"], merged["method"]) == ("1", _PR2["title"], "rule")
    assert merged["flag"] == "x"


@pytest.mark.parametrize(
    "form",
    [_row(1, 1, "10", "REQUEST FOR AUTHORIZATION"), _row(1, 1, "100", "WORK STATUS REPORT")],
    ids=["rfa", "work status"],
)
def test_an_rfa_or_work_status_before_its_visit_stays_its_own_row(monkeypatch, form):
    """DEMONSTRATES 2026-11-24: a row that opened on the RFA form was summarized as the form, so a
    form BEFORE its visit is never asked about and never merged; the export fold joins the two."""
    same, asked = _answering(2)
    monkeypatch.setattr(visit_merge, "_same_author", same)
    rows = [form, _row(2, 3)]

    out, stats = visit_merge.merge_visit_pieces("/x.pdf", rows)

    assert asked == []
    assert stats == {"candidates": 0, "merged": 0}
    assert [(r["start"], r["end"], r["category"]) for r in out] == [
        (1, 1, form["category"]),
        (2, 3, "1"),
    ]


def test_a_form_between_two_pieces_of_one_visit_still_joins_them(monkeypatch):
    """GUARD: the rule is about the row's FIRST piece - a PR-2 cut around its own RFA page is one
    row again, opening on the PR-2."""
    same, asked = _answering(3, 4)
    monkeypatch.setattr(visit_merge, "_same_author", same)
    rows = [_PR2, _row(3, 3, "10", "REQUEST FOR AUTHORIZATION"), _row(4, 5)]

    out, _ = visit_merge.merge_visit_pieces("/x.pdf", rows)

    assert sorted(asked) == [3, 4]
    assert [(r["start"], r["end"], r["category"], r["title"]) for r in out] == [
        (1, 5, "1", "PR-2 PROGRESS REPORT")
    ]


def test_a_merge_never_lands_on_a_lone_form(monkeypatch):
    """GUARD: the check above the form said no, so a yes below it would open the row on the form;
    the boundary keeps its split."""
    same, _ = _answering(4)
    monkeypatch.setattr(visit_merge, "_same_author", same)
    rows = [_PR2, _row(3, 3, "100", "WORK STATUS REPORT"), _row(4, 5)]

    out, _ = visit_merge.merge_visit_pieces("/x.pdf", rows)

    assert [(r["start"], r["end"]) for r in out] == [(1, 2), (3, 3), (4, 5)]


def test_a_run_of_confirmed_pieces_collapses_into_one_row_and_the_rest_stay(monkeypatch):
    """DEMONSTRATES a PR-2 in two pieces plus its RFA, then an unrelated study, kept apart."""
    same, asked = _answering(3, 4)
    monkeypatch.setattr(visit_merge, "_same_author", same)
    rows = [_PR2, _PR2_PAGE, _row(4, 4, "10", "REQUEST FOR AUTHORIZATION"), _row(5, 6, "3", "MRI")]

    out, stats = visit_merge.merge_visit_pieces("/x.pdf", rows)

    assert sorted(asked) == [3, 4]  # the study is never asked about
    assert [(r["start"], r["end"], r["category"]) for r in out] == [(1, 4, "1"), (5, 6, "3")]
    assert stats == {"candidates": 2, "merged": 2}
    assert out[-1]["end"] == rows[-1]["end"]  # still a tiling of the record


def test_a_no_keeps_the_boundary(monkeypatch):
    """GUARD: a candidate the model does not confirm keeps the split segmentation drew."""
    same, asked = _answering()
    monkeypatch.setattr(visit_merge, "_same_author", same)

    out, stats = visit_merge.merge_visit_pieces("/x.pdf", [_PR2, _RFA])

    assert asked == [3]
    assert [(r["start"], r["end"]) for r in out] == [(1, 2), (3, 3)]
    assert stats == {"candidates": 1, "merged": 0}


def test_an_unanswered_check_keeps_the_boundary(monkeypatch):
    """GUARD: a check the pool never finished merges nothing - the pool timeout path."""
    from app.services.pools import PoolTimeout

    def _timed_out(futures, _timeout):
        raise PoolTimeout(list(futures))
        yield  # pragma: no cover - makes this a generator, as drain_pool is

    monkeypatch.setattr(visit_merge, "drain_pool", _timed_out)
    monkeypatch.setattr(visit_merge, "_same_author", lambda *_a: True)

    out, stats = visit_merge.merge_visit_pieces("/x.pdf", [_PR2, _RFA], pool_timeout=1)

    assert len(out) == 2
    assert stats == {"candidates": 1, "merged": 0}


def test_the_log_names_page_ranges_and_counts_never_a_title(monkeypatch, caplog):
    """GUARD on the patient-data rule: counts and page ranges only."""
    same, _ = _answering(3)
    monkeypatch.setattr(visit_merge, "_same_author", same)
    secret = "JANE ROE, N.P. VALLEY CLINIC. PR-2"
    with caplog.at_level(logging.INFO, logger="app.services.visit_merge"):
        visit_merge.merge_visit_pieces("/x.pdf", [_row(1, 2, title=secret), _RFA])

    assert "pages 3-3 joined pages 1-2" in caplog.text
    assert "JANE ROE" not in caplog.text


def test_progress_is_reported_as_boundary_checks(monkeypatch):
    same, _ = _answering(3)
    monkeypatch.setattr(visit_merge, "_same_author", same)
    calls = []

    visit_merge.merge_visit_pieces("/x.pdf", [_PR2, _RFA], progress=lambda *a: calls.append(a))

    assert calls == [("verifying", 0, 1), ("verifying", 1, 1)]


# --- the call itself -------------------------------------------------------------------------


def _stub_provider(monkeypatch, reply="YES", error=None):
    """Route `visit_merge.provider_for_stage` to a stub that records the stage and the kwargs, and
    render each page as a fake image part naming its page."""
    seen = {}

    class _Provider:
        def generate_choice(self, **kwargs):
            seen.update(kwargs)
            if error is not None:
                raise error
            return SimpleNamespace(text=reply)

    def _resolver(stage, *_a, **_k):
        seen["resolved"] = stage
        return _Provider()

    def _pages(_pdf, start, end, max_pages, *_a, **_k):
        assert (start, end, max_pages) == (start, start, 1)
        return [ImagePart(data=f"page-{start}".encode(), mime_type="image/jpeg")]

    monkeypatch.setattr(visit_merge, "provider_for_stage", _resolver)
    monkeypatch.setattr(visit_merge, "page_image_parts", _pages)
    return seen


def test_the_check_asks_the_verify_stage_with_each_rows_edge_pages(monkeypatch):
    """DEMONSTRATES the request: through the seam on the `verify` stage and its model, the first and
    last page of each row as images first, the same-author question last, YES or NO only."""
    seen = _stub_provider(monkeypatch)

    assert visit_merge._same_author("/x.pdf", _row(1, 4), _row(5, 5, "10", "RFA")) is True

    assert seen["resolved"] == "verify"
    assert seen["stage"] == "verify"
    assert seen["model"] == get_settings().model_for_stage("verify")
    assert seen["choices"] == ["YES", "NO"]
    assert seen["temperature"] == 0.0
    assert seen["system"] == visit_merge._SAME_AUTHOR_SYSTEM
    parts = seen["parts"]
    assert [p.data for p in parts[:-1]] == [b"page-1", b"page-4", b"page-5"]
    assert isinstance(parts[-1], TextPart)
    assert "Did the SAME doctor or provider write or sign both" in parts[-1].text
    assert "Document A: pages 1-4" in parts[-1].text
    assert "Document B: pages 5-5" in parts[-1].text


@pytest.mark.parametrize("reply", ["NO", "", "MAYBE", "YES, probably"])
def test_only_a_clear_yes_merges(monkeypatch, reply):
    """GUARD: an unclear reply is a no."""
    _stub_provider(monkeypatch, reply=reply)
    assert visit_merge._same_author("/x.pdf", _PR2, _RFA) is False


def test_a_failed_call_merges_nothing(monkeypatch):
    """GUARD: an error keeps the boundary - a merge on missing evidence would hide a document."""
    _stub_provider(monkeypatch, error=RuntimeError("the backend is unhappy"))
    assert visit_merge._same_author("/x.pdf", _PR2, _RFA) is False


def test_a_stop_is_not_swallowed(monkeypatch):
    """GUARD: the reviewer's Stop unwinds to the job runner, never read as a model failure."""
    _stub_provider(monkeypatch, error=JobCancelled(0, 0))
    with pytest.raises(JobCancelled):
        visit_merge._same_author("/x.pdf", _PR2, _RFA)


# --- the setting -----------------------------------------------------------------------------


def test_the_setting_is_off_by_default():
    assert get_settings().__class__.model_fields["merge_visit_pieces"].default is False


def _segment_two_pieces(monkeypatch, enabled):
    import app.services.segment_engine as se

    monkeypatch.setattr(se, "extract_injury_date", lambda *a, **k: "-")
    monkeypatch.setattr(se, "byte_budgeted_windows", lambda *a, **k: [(1, 3)])
    monkeypatch.setattr(se, "_window_rows", lambda *_a: [dict(_PR2), dict(_RFA)])
    monkeypatch.setattr(se, "_categorize", lambda pdf_path, row, *_a, **_kw: row)
    monkeypatch.setattr(se.get_settings(), "verify_merge", False)
    monkeypatch.setattr(se.get_settings(), "merge_visit_pieces", enabled)
    monkeypatch.setattr(visit_merge, "_same_author", lambda *_a: True)
    return se.run_segmentation("/x.pdf", total_pages=3)


def test_segmentation_merges_a_visits_pieces_when_the_setting_is_on(monkeypatch):
    """DEMONSTRATES the wiring: the pass runs at the end of segmentation, before injury dates."""
    rows = _segment_two_pieces(monkeypatch, enabled=True)
    assert [(r["start"], r["end"], r["category"]) for r in rows] == [(1, 3, "1")]


def test_segmentation_leaves_the_draft_alone_when_the_setting_is_off(monkeypatch):
    """GUARD: off - the default - changes nothing."""
    rows = _segment_two_pieces(monkeypatch, enabled=False)
    assert [(r["start"], r["end"]) for r in rows] == [(1, 2), (3, 3)]


# --- merge HINTS for one visit's pieces (VISIT_MERGE_HINTS) -----------------------------------


def _no_model(*_a, **_k):
    raise AssertionError("a visit hint must not call the model")


def test_a_visit_piece_boundary_gets_a_hint_with_no_model_call(monkeypatch):
    """DEMONSTRATES: the candidate rule turned into hints - the reviewer decides, nothing merges."""
    monkeypatch.setattr(visit_merge, "_same_author", _no_model)
    rows = [dict(_PR2), dict(_RFA), _row(4, 6, "1", date="02/05/2026")]
    out, hinted = visit_merge.hint_visit_pieces(rows)
    assert [(r["start"], r["end"]) for r in out] == [(1, 2), (3, 3), (4, 6)]
    assert [bool(r.get("suggest_merge")) for r in out] == [False, True, False]
    assert hinted == 1
    assert "suggest_merge" not in rows[1], "the caller's own rows must come back untouched"


@pytest.mark.parametrize(
    ("prev", "row"),
    [
        (_PR2, _STUDY),  # a diagnostic study is always its own entry
        (_THERAPY, _row(2, 2, "1", "PR-2 PROGRESS REPORT")),  # 1 next to 5 is not one visit
        (_PR2, _row(3, 3, date="02/05/2026")),  # two dates
    ],
    ids=["study", "1+5", "two dates"],
)
def test_no_hint_where_the_pieces_are_not_one_visit(prev, row):
    """GUARD: the hint follows the candidate rule exactly."""
    out, hinted = visit_merge.hint_visit_pieces([dict(prev), dict(row)])
    assert hinted == 0
    assert not any(r.get("suggest_merge") for r in out)


_PR4 = _row(1, 2, "2", "PR-4 PERMANENT AND STATIONARY REPORT")
_PR4_PAGE = _row(3, 3, "2", "PR-4 PERMANENT AND STATIONARY REPORT")


@pytest.mark.parametrize(
    ("prev", "row"),
    [
        (_PR4, _PR4_PAGE),  # one PR-4 cut in two
        (_PR2, _PR4_PAGE),  # a PR-2 page, then the PR-4
        (_PR4, _PR2_PAGE),  # the PR-4, then a PR-2 page
        (_PR4, _RFA),  # the PR-4's RFA
        (_PR4, _SLIP_100),  # the PR-4's work status
    ],
    ids=["2+2", "1+2", "2+1", "pr4+rfa", "pr4+work status"],
)
def test_a_pr4s_pieces_get_a_hint(prev, row):
    """DEMONSTRATES 2026-11-05: reviewers join a same-date PR-4 with a PR-2 or another PR-4 piece
    (134 of 179 new hints on Gemini's drafts, 19 of 29 on ours)."""
    out, hinted = visit_merge.hint_visit_pieces([dict(prev), dict(row)])
    assert hinted == 1
    assert out[1]["suggest_merge"] is True


@pytest.mark.parametrize(
    ("prev", "row"),
    [
        (_PR4, _row(3, 3, "1", date="02/05/2026")),  # a PR-4 and a PR-2 of two dates
        (_PR4, _row(3, 3, "5", "PHYSICAL THERAPY NOTE")),  # 2 next to 5: joined 9-26% of the time
        (_THERAPY, _row(2, 2, "2", "PR-4 PERMANENT AND STATIONARY REPORT")),  # 5 next to 2
        (_PR4, _STUDY),  # a diagnostic study is always its own entry
        (_row(1, 2, "8", "OPERATIVE REPORT"), _row(3, 3, "8", "OPERATIVE REPORT")),  # 8+8 not added
        (_row(1, 2, "14", "LAB"), _row(3, 3, "14", "LAB")),  # 14+14 not added
    ],
    ids=["two dates", "2+5", "5+2", "2+3", "8+8", "14+14"],
)
def test_no_hint_for_the_pairs_left_out(prev, row):
    """GUARD: only the PR-4 pairs were added; 1|5, 2|5, a study and the other same-category pairs
    stay without a hint."""
    out, hinted = visit_merge.hint_visit_pieces([dict(prev), dict(row)])
    assert hinted == 0
    assert not any(r.get("suggest_merge") for r in out)


@pytest.mark.parametrize(("prev", "row"), [(_PR4, _PR4_PAGE), (_PR2, _PR4_PAGE), (_PR4, _RFA)])
def test_the_visit_merge_does_not_ask_about_a_pr4(prev, row):
    """GUARD: MERGE_VISIT_PIECES keeps its candidates - its same-doctor check was never measured on
    a PR-4, so the PR-4 pairs are hints only."""
    assert visit_merge.candidate_indices([dict(prev), dict(row)]) == []
    assert visit_merge.hint_candidate_indices([dict(prev), dict(row)]) == [1]


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        # the RFA before the PR-2: no hint, it would open the row on the form
        ([_row(1, 1, "10", "REQUEST FOR AUTHORIZATION"), _row(2, 3)], [False, False]),
        # an RFA before a PR-4: the same
        ([_row(1, 1, "10", "REQUEST FOR AUTHORIZATION"), _PR4_PAGE], [False, False]),
        # a PR-2, its RFA page, the PR-2's next page: both boundaries, the row opens on the PR-2
        ([_PR2, _RFA, _row(4, 5)], [False, True, True]),
    ],
    ids=["rfa+pr2", "rfa+pr4", "pr2+rfa+pr2"],
)
def test_no_hint_opens_a_row_on_an_rfa(rows, expected):
    """DEMONSTRATES 2026-11-24: a hint below an RFA is given only when the RFA is hinted into the
    visit above it - applying the hints never makes a row that opens on the form. A work status is
    the one exception, below."""
    out, _ = visit_merge.hint_visit_pieces([dict(r) for r in rows])
    assert [bool(r.get("suggest_merge")) for r in out] == expected


def test_a_boundary_the_verify_pass_already_hinted_is_not_counted_twice():
    rows = [dict(_PR2), {**_RFA, "suggest_merge": True}]
    out, hinted = visit_merge.hint_visit_pieces(rows)
    assert hinted == 0
    assert out[1]["suggest_merge"] is True


def test_the_hint_setting_is_on_by_default():
    """The senior reviewer, 2026-12-09: same-date pieces of one visit are offered as merges and the
    reviewer decides (the workbench's "Needs a look" lists them). False turns it off."""
    assert get_settings().__class__.model_fields["visit_merge_hints"].default is True


def test_compose_passes_the_hint_setting_on_by_default():
    """GUARD: compose names the setting for every backend container, so ITS default is what a box
    without the line in `.env` runs - a `false` left there would keep the hints off everywhere."""
    from pathlib import Path

    compose = (Path(__file__).resolve().parents[2] / "docker-compose.yml").read_text("utf-8")
    assert "VISIT_MERGE_HINTS: ${VISIT_MERGE_HINTS:-true}" in compose


def _segment_with_hints(monkeypatch, hints, merge):
    import app.services.segment_engine as se

    monkeypatch.setattr(se, "extract_injury_date", lambda *a, **k: "-")
    monkeypatch.setattr(se, "byte_budgeted_windows", lambda *a, **k: [(1, 3)])
    monkeypatch.setattr(se, "_window_rows", lambda *_a: [dict(_PR2), dict(_RFA)])
    monkeypatch.setattr(se, "_categorize", lambda pdf_path, row, *_a, **_kw: row)
    monkeypatch.setattr(se.get_settings(), "verify_merge", False)
    monkeypatch.setattr(se.get_settings(), "visit_merge_hints", hints)
    monkeypatch.setattr(se.get_settings(), "merge_visit_pieces", merge)
    monkeypatch.setattr(visit_merge, "_same_author", lambda *_a: True)
    return se.run_segmentation("/x.pdf", total_pages=3)


def test_segmentation_hints_a_visits_pieces_when_the_setting_is_on(monkeypatch):
    """DEMONSTRATES the wiring: the rows stay as segmentation cut them; the boundary has a hint."""
    rows = _segment_with_hints(monkeypatch, hints=True, merge=False)
    assert [(r["start"], r["end"]) for r in rows] == [(1, 2), (3, 3)]
    assert [bool(r.get("suggest_merge")) for r in rows] == [False, True]


def test_segmentation_hints_nothing_when_the_setting_is_off(monkeypatch):
    """GUARD: off - the default - is today's draft."""
    rows = _segment_with_hints(monkeypatch, hints=False, merge=False)
    assert not any(r.get("suggest_merge") for r in rows)


def test_merged_pieces_are_not_hinted_as_well(monkeypatch):
    """GUARD: with MERGE_VISIT_PIECES on, the pieces are merged, not offered."""
    rows = _segment_with_hints(monkeypatch, hints=True, merge=True)
    assert [(r["start"], r["end"]) for r in rows] == [(1, 3)]
    assert not rows[0].get("suggest_merge")


# A WORK STATUS BEFORE ITS VISIT IS HINTED (2026-12-17). The senior reviewer's error log asked for a
# merge flag on a work status slip and the first report after it, and on a work status report and the
# progress report after it. On the live box reviewers joined such a work status into the same-date
# PR-2 274 times of 321 and into a PR-4 22 of 40.
@pytest.mark.parametrize(
    "rows",
    [
        [_row(1, 1, "1", "WORK STATUS REPORT"), _row(2, 4)],
        [_row(1, 1, "100", "WORK STATUS"), _row(2, 4)],
        [_row(1, 1, "1", "WORK ACTIVITY STATUS REPORT"), _PR4_PAGE],
        [_row(1, 1, "1", "RETURN TO WORK"), _row(2, 4, "2", "DOCTOR'S FIRST REPORT")],
    ],
    ids=["ws1+pr2", "ws100+pr2", "activity status+pr4", "return to work+dfr"],
)
def test_a_work_status_before_its_visit_is_hinted(rows):
    """DEMONSTRATES: the boundary below the work status is hinted - and only hinted."""
    out, hinted = visit_merge.hint_visit_pieces([dict(r) for r in rows])
    assert [bool(r.get("suggest_merge")) for r in out] == [False, True]
    assert hinted == 1
    assert visit_merge.candidate_indices([dict(r) for r in rows]) == []
    merged, stats = visit_merge.auto_merge_visit_pieces([dict(r) for r in rows])
    assert len(merged) == 2
    assert stats["merged"] == 0


@pytest.mark.parametrize(
    "rows",
    [
        # a therapy note after the work status
        [_row(1, 1, "1", "WORK STATUS REPORT"), _THERAPY_2],
        # another date
        [_row(1, 1, "1", "WORK STATUS REPORT", date="02/03/2026"), _row(2, 4)],
        # no date known
        [_row(1, 1, "1", "WORK STATUS REPORT", date="-"), _row(2, 4, date="-")],
        # a study after it
        [_row(1, 1, "1", "WORK STATUS REPORT"), _row(2, 2, "3", "X-RAY OF THE KNEE")],
    ],
    ids=["ws+therapy", "other date", "no date", "ws+study"],
)
def test_a_work_status_before_anything_else_is_not_hinted(rows):
    """GUARD: only a PR-2 or a PR-4 of the same known date."""
    out, hinted = visit_merge.hint_visit_pieces([dict(r) for r in rows])
    assert [bool(r.get("suggest_merge")) for r in out] == [False, False]
    assert hinted == 0
