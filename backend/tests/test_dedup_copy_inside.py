"""A copy behind other pages is shown to the confirm call from where the copy starts.

The senior reviewer's error log, 2026-12-17: one progress report was in a record twice - alone on
three pages, and again inside a five-page row whose first pages are other paperwork. The confirm
call read each member's first 1,500 characters, compared two different texts, and the report was
summarized twice. When the confirm call, asked as before, leaves such members out of every group,
`dedup._second_look` asks once more with the member that holds the copy shown from where the other
member's opening is found inside it (`_excerpts`, `_copy_start`).

DEMONSTRATES: the reported shape (a copy after other paperwork, with OCR noise), the earliest of two
copies, and the second look: asked only after the first asking found nothing for those members,
with the moved excerpt and its note.
GUARDS: a report and its re-scan, unrelated texts, a short opening, a member that opens with one
member and holds another later, a weak match, and an unchanged request when nothing moves.
Synthetic text only; the model call is stubbed.
"""

import difflib

import pytest

from app.services import dedup
from tests.test_dedup import _Resp, _stub_provider

_REPORT = " ".join(
    f"finding{n} noted at exam with value {n * 3} plan item{n} reviewed" for n in range(40)
)
_PAPERWORK = " ".join(f"fax cover page{n} sent to office{n} attention clerk{n}" for n in range(40))
_RFA = " ".join(f"request{n} for service{n} code {n * 7} approved{n}" for n in range(40))


def _rescanned(text: str) -> str:
    """``text`` as a second scan reads it: other line breaks and an OCR slip every 12th word."""
    words = text.split()
    return "\n".join(
        " ".join(w + "l" if (i + k) % 12 == 11 else w for k, w in enumerate(words[i : i + 9]))
        for i in range(0, len(words), 9)
    )


def _excerpt(members, i):
    return dedup._excerpts(members)[i]


def test_a_copy_behind_other_paperwork_is_shown_from_where_it_starts():
    """DEMONSTRATES the reported shape."""
    alone = {"text": _REPORT}
    inside = {"text": _PAPERWORK + "\n" + _rescanned(_REPORT)}
    excerpt, part_way = _excerpt([alone, inside], 1)
    assert part_way
    assert excerpt.startswith("finding0")
    assert _excerpt([alone, inside], 0) == (_REPORT[: dedup._EXCERPT_CHARS], False)
    plain = inside["text"][: dedup._EXCERPT_CHARS]
    before = difflib.SequenceMatcher(None, alone["text"][:1500], plain, autojunk=False).ratio()
    after = difflib.SequenceMatcher(None, alone["text"][:1500], excerpt, autojunk=False).ratio()
    assert before < 0.4
    assert after > 0.9


@pytest.mark.parametrize(
    "texts",
    [
        [_REPORT, _rescanned(_REPORT)],  # a report and its re-scan: both open the same way
        [_REPORT, _PAPERWORK],  # nothing shared
        ["short note nine words only here at the end", _PAPERWORK + " " + _REPORT],
        [_REPORT + " " + _RFA, _REPORT, _RFA],  # opens with the report, holds the RFA later
        [" ".join(_REPORT.split()[:12]) + " " + _PAPERWORK, _REPORT],  # a fifth of the opening
        [_PAPERWORK + " " + " ".join(_REPORT.split()[:12]) + " " + _RFA, _REPORT],  # ... later
        [_PAPERWORK + " " + " ".join(_REPORT.split()[:8]) * 20, _REPORT],  # a phrase, repeated
    ],
    ids=[
        "re-scan",
        "unrelated",
        "short opening",
        "opens with one member",
        "weak match",
        "weak match later",
        "repeated phrase",
    ],
)
def test_nothing_else_moves(texts):
    """GUARDS: only a member holding another's opening further in, and not opening with one."""
    members = [{"text": t} for t in texts]
    assert [excerpt for excerpt, _ in dedup._excerpts(members)] == [
        t[: dedup._EXCERPT_CHARS] for t in texts
    ]
    assert all(not part_way for _, part_way in dedup._excerpts(members))


def test_the_earliest_copy_places_the_excerpt():
    """DEMONSTRATES: a member holding two others' openings further in is read from the first."""
    members = [{"text": _PAPERWORK + " " + _REPORT + " " + _RFA}, {"text": _REPORT}, {"text": _RFA}]
    excerpt, part_way = _excerpt(members, 0)
    assert part_way
    assert excerpt.startswith("finding0")


def test_an_opening_scattered_across_a_document_places_nothing():
    """GUARD: the phrases of an opening must sit together. Here it comes in six-word pieces, each
    20 words from the next: together they hold most of its phrases, but no window holds half."""
    opening, filler = _REPORT.split()[:60], _PAPERWORK.split()
    scattered = " ".join(" ".join(opening[i : i + 6] + filler[i : i + 20]) for i in range(0, 60, 6))
    assert dedup._copy_start(scattered, _REPORT) is None


def test_a_short_opening_places_nothing():
    """GUARD: fewer than `_MIN_SHINGLES` distinct shingles is too little to place anything by."""
    assert dedup._copy_start(_PAPERWORK + " " + _REPORT, "finding0 noted at exam") is None


# --- the second look ------------------------------------------------------------------------------

_ALONE = {"title": "PROGRESS REPORT", "date": "11/09/2011", "text": _REPORT}
_INSIDE = {"title": "PROGRESS REPORT", "date": "11/09/2011", "text": _PAPERWORK + "\n" + _REPORT}


def _answers(monkeypatch, *replies):
    """The model answers ``replies`` in turn (a list of indices, or an exception to raise); returns
    the blocks of each call."""
    calls = []
    queue = list(replies)

    def _reply(**kwargs):
        calls.append(kwargs["parts"][0].text.split("\n\n---\n\n"))
        reply = queue.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return _Resp({"duplicate_indices": reply})

    _stub_provider(monkeypatch, _reply)
    return calls


def test_the_second_look_finds_the_copy_the_first_missed(monkeypatch):
    """DEMONSTRATES the reported case: asked as before, the model finds nothing; asked again with
    the copy shown from where it starts, it finds the pair."""
    calls = _answers(monkeypatch, [], [1, 2])
    groups = dedup.confirm_groups([_ALONE, _INSIDE], model="m")
    assert len(groups) == 1
    assert groups[0][0] is _ALONE
    assert groups[0][1] is _INSIDE
    first, second = calls
    assert first == [
        f"[1] title: PROGRESS REPORT | date: 11/09/2011\n{_REPORT[:1500]}",
        f"[2] title: PROGRESS REPORT | date: 11/09/2011\n{_INSIDE['text'][:1500]}",
    ]
    assert second[0] == first[0]
    assert second[1] == (
        f"[2] title: PROGRESS REPORT | date: 11/09/2011{dedup._PART_WAY}\n{_REPORT[:1500]}"
    )


def test_what_the_first_asking_finds_is_kept_and_not_asked_again(monkeypatch):
    """GUARD: the first asking's group stands, and no second look is made for it."""
    calls = _answers(monkeypatch, [1, 2])
    groups = dedup.confirm_groups([_ALONE, _INSIDE], model="m")
    assert len(groups) == 1
    assert len(calls) == 1


def test_no_second_look_without_a_copy_inside(monkeypatch):
    """GUARD: members that hold no copy of each other are asked once, as before."""
    members = [
        {"title": "A", "date": "1", "text": _REPORT},
        {"title": "B", "date": "1", "text": _RFA},
    ]
    calls = _answers(monkeypatch, [])
    assert dedup.confirm_groups(members, model="m") == []
    assert len(calls) == 1


def test_a_failed_second_look_adds_nothing(monkeypatch):
    """GUARD: unlike the first asking, whose failure surfaces the whole candidate, a failed second
    look leaves the members out, as the first asking did."""
    _answers(monkeypatch, [], RuntimeError("model down"))
    assert dedup.confirm_groups([_ALONE, _INSIDE], model="m") == []


def test_a_stop_during_the_second_look_propagates(monkeypatch):
    from app.worker.failures import JobCancelled

    _answers(monkeypatch, [], JobCancelled(1, 2))
    with pytest.raises(JobCancelled):
        dedup.confirm_groups([_ALONE, _INSIDE], model="m")


def test_the_second_look_asks_again_about_what_is_left(monkeypatch):
    """DEMONSTRATES: like the first asking, a second group among the rest is asked for."""
    other_alone = {"title": "RFA", "date": "11/09/2011", "text": _RFA}
    envelope = " ".join(f"envelope{n} mailed to clinic{n} postage{n}" for n in range(40))
    other_inside = {"title": "RFA", "date": "11/09/2011", "text": envelope + " " + _RFA}
    calls = _answers(monkeypatch, [], [1, 2], [1, 2])
    groups = dedup.confirm_groups([_ALONE, _INSIDE, other_alone, other_inside], model="m")
    assert [[m["title"] for m in g] for g in groups] == [
        ["PROGRESS REPORT", "PROGRESS REPORT"],
        ["RFA", "RFA"],
    ]
    assert len(calls) == 3


def test_the_request_is_unchanged_when_nothing_moves(monkeypatch):
    """GUARD: the first asking's blocks read exactly as before."""
    members = [
        {"title": "A", "date": "1", "text": _REPORT},
        {"title": "B", "date": "2", "text": _rescanned(_REPORT)},
    ]
    calls = _answers(monkeypatch, [1, 2])
    dedup.confirm_cluster(members, model="m")
    assert calls == [
        [
            f"[1] title: A | date: 1\n{_REPORT[:1500]}",
            f"[2] title: B | date: 2\n{_rescanned(_REPORT)[:1500]}",
        ]
    ]
