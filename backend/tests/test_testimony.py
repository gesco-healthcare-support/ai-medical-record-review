"""A deposition's summary is written from its testimony only.

The senior reviewer, 2026-12-15: after he merged a deposition with its closing paperwork, its summary
ended with a paragraph about the reporter's certificate, a cover letter and a blank errata sheet -
"Could we ensure it only includes the actual deposition in the summary". The summary now reads the
transcript from its first page of questions and answers to its last (`testimony.testimony_span`),
the definition the billing sheet's deposition page count already uses. Measured read-only on the
live box (2026-12-16): over the 224 stored deposition summaries the cut applies to 200 and leaves no
page of questions and answers outside it. Synthetic pages only; no model is called.
"""

from types import SimpleNamespace

from app.config import get_settings
from app.services import summarize_engine as se
from app.services import testimony
from app.services.ocr import FRONT_MATTER_MARKER, UNNUMBERED_MARKER, page_marker
from tests.test_summarize_engine import _NO_ISSUES, _clean, _fake_generate, _row

_QA = "\n".join(f"{n} {'Q' if n % 2 else 'A'}. Line {n} of the testimony." for n in range(1, 9))
_COVER = "SUPERIOR COURT\nDEPOSITION OF THE WITNESS\nTaken on behalf of the defendant"
_APPEARANCES = "APPEARANCES:\nFor the applicant: counsel\nFor the defendant: counsel"
_INDEX = "INDEX\nEXAMINATION BY COUNSEL 3\nEXHIBITS: none"
_CERTIFICATE = "REPORTER'S CERTIFICATE\nI, the certified shorthand reporter, certify that ..."
_ERRATA = "ERRATA SHEET\nPage Line Change Reason"
_EXHIBIT = "Exhibit 1\nMedical record of the applicant"

# Record pages 418-440 of a transcript whose printed page 1 is record page 420.
_OFFSET = -419
_PAGES = {
    418: _COVER,
    419: _COVER,
    420: _APPEARANCES,
    421: _INDEX,
    **{p: _QA for p in range(422, 434)},
    434: _CERTIFICATE,
    435: _ERRATA,
    **{p: _EXHIBIT for p in range(436, 441)},
}


def _marked(pages, offset=0):
    return "".join(f"{page_marker(p, offset)}\n{text}\n" for p, text in sorted(pages.items()))


# --- the span -------------------------------------------------------------------------------------


def test_the_span_runs_from_the_first_page_of_testimony_to_the_last():
    """DEMONSTRATES: the cover, appearances and index before and the certificate, errata and
    exhibits after are cut away; every page of questions and answers stays."""
    span = testimony.testimony_span(_marked(_PAGES, _OFFSET))
    assert span is not None
    assert (span.first, span.last) == (3, 14)
    assert span.text.startswith("Page 3:\n")
    assert span.text.count("Page ") == 12
    for gone in (_COVER, _APPEARANCES, _INDEX, _CERTIFICATE, _ERRATA, _EXHIBIT):
        assert gone not in span.text
    assert FRONT_MATTER_MARKER not in span.text


def test_a_page_without_questions_inside_the_testimony_is_kept():
    """GUARD: colloquy or an exhibit read into the record mid-transcript stays in the summary."""
    pages = dict(_PAGES) | {427: "(A recess was taken.)", 428: _EXHIBIT}
    span = testimony.testimony_span(_marked(pages, _OFFSET))
    assert span is not None
    assert (span.first, span.last) == (3, 14)
    assert "(A recess was taken.)" in span.text
    assert _EXHIBIT in span.text


def test_two_transcripts_in_one_row_are_both_kept():
    """GUARD: two volumes merged into one row keep everything from the first one's testimony to the
    second one's, the paperwork between them included - even when that paperwork runs longer than
    any gap inside one transcript, so the two count as two transcripts."""
    first = {p: _QA for p in range(1, 7)}
    between = {7: _CERTIFICATE, 8: _ERRATA, 9: _EXHIBIT, 10: _EXHIBIT, 11: _COVER}
    between |= {12: _APPEARANCES, 13: _INDEX, 14: _COVER}
    second = {p: _QA for p in range(15, 21)}
    span = testimony.testimony_span(_marked(first | between | second | {21: _CERTIFICATE}))
    assert span is not None
    assert (span.first, span.last) == (1, 20)
    assert _CERTIFICATE in span.text
    assert _INDEX in span.text


def test_too_little_testimony_leaves_the_text_as_it_is():
    """GUARD: fewer than five pages of questions and answers is no transcript (a report quoting a
    deposition, a notice): nothing is cut."""
    pages = {1: _COVER, 2: _QA, 3: _QA, 4: _QA, 5: _QA, 6: _CERTIFICATE}
    assert testimony.testimony_span(_marked(pages)) is None


def test_nothing_outside_the_testimony_leaves_the_text_as_it_is():
    assert testimony.testimony_span(_marked({p: _QA for p in range(1, 8)})) is None


def test_unnumbered_and_condensed_pages_are_read_by_their_markers():
    """DEMONSTRATES: a condensed transcript's text, one marker per transcript page and an unnumbered
    marker for a sheet that is not one, is cut the same way."""
    marked = (
        f"{FRONT_MATTER_MARKER}\n{_COVER}\n"
        + "".join(f"Page {n}:\n{_QA}\n" for n in range(1, 9))
        + f"{UNNUMBERED_MARKER}\n{_ERRATA}\n"
    )
    span = testimony.testimony_span(marked)
    assert span is not None
    assert (span.first, span.last) == (1, 8)
    assert UNNUMBERED_MARKER not in span.text


# --- the summary --------------------------------------------------------------------------------


def _wired(monkeypatch, errored=()):
    text = _marked(_PAGES, _OFFSET)
    monkeypatch.setattr(se, "has_condensed_sheets", lambda *a, **k: False)
    monkeypatch.setattr(se, "transcript_page_offset", lambda *a, **k: _OFFSET)
    monkeypatch.setattr(
        se,
        "extract_pages_with_report",
        lambda path, pages, mark_pages=False, **_kw: (text, _clean(pages, errored=errored)),
    )


def test_a_depositions_source_is_its_testimony(monkeypatch):
    """DEMONSTRATES the report: the text the summary is written from holds no closing paperwork, and
    the record pages it covers are known for the images."""
    _wired(monkeypatch)
    source = se._deposition_source_text("/x.pdf", _row(start=418, end=440, category="9"))
    assert source.text.startswith("Page 3:\n")
    assert _CERTIFICATE not in source.text
    assert _ERRATA not in source.text
    assert (source.first_page, source.last_page) == (422, 433)
    assert source.page_offset == _OFFSET


def test_a_condensed_transcript_is_cut_to_its_testimony(monkeypatch):
    """DEMONSTRATES: a transcript printed four pages to a sheet is cut in transcript pages; its
    images and notices stay the row's, as those numbers are not record pages."""
    marked = (
        f"{FRONT_MATTER_MARKER}\n{_COVER}\n"
        + "".join(f"Page {n}:\n{_QA}\n" for n in range(1, 9))
        + f"Page 9:\n{_CERTIFICATE}\nPage 10:\n{_ERRATA}\n"
    )
    monkeypatch.setattr(se, "has_condensed_sheets", lambda *a, **k: True)
    monkeypatch.setattr(
        se,
        "extract_condensed_transcript",
        lambda path, pages: (
            marked,
            _clean(pages, errored=(3,)),
            SimpleNamespace(unreadable=None, condensed=True),
        ),
    )
    source = se._deposition_source_text("/x.pdf", _row(start=1, end=4, category="9"))
    assert source.text.startswith("Page 1:\n")
    assert _COVER not in source.text
    assert _CERTIFICATE not in source.text
    assert source.condensed
    assert (source.first_page, source.last_page) == (None, None)
    assert source.notice_pages == [3]


def test_a_page_cut_away_carries_no_notice(monkeypatch):
    """GUARD: a cover that could not be read is no longer part of the summary, so no sentence names
    it; a failed page inside the testimony is still named, and every failure is still reported."""
    _wired(monkeypatch, errored=(419, 425))
    source = se._deposition_source_text("/x.pdf", _row(start=418, end=440, category="9"))
    assert source.unreadable_pages == [419, 425]
    assert source.notice_pages == [425 + _OFFSET]


def test_the_summary_is_written_from_the_testimony_and_its_images(monkeypatch):
    """DEMONSTRATES end to end: the body call is handed the testimony's text, and its page images
    are the testimony's pages, not the cover's."""
    _wired(monkeypatch)
    monkeypatch.setattr(get_settings(), "summary_multimodal", True)
    images = []
    monkeypatch.setattr(
        se,
        "page_image_parts",
        lambda path, start, end, cap=None, **kw: images.append((start, end)) or [],
    )
    seen = []

    def generate(model, system_msg, user_text, temperature, max_output_tokens=None):
        seen.append(user_text)
        return _fake_generate(model, system_msg, user_text, temperature, max_output_tokens)

    monkeypatch.setattr(se, "_generate", generate)
    monkeypatch.setattr(se, "verify_summary", lambda *a, **k: _NO_ISSUES)
    se.summarize_row("/x.pdf", _row(start=418, end=440, category="9"), prompt="P")
    assert (422, 433) in images
    body = [str(u) for u in seen if "Page 3:" in str(u)]
    assert body, "the body call was handed the testimony"
    assert all(_CERTIFICATE not in b for b in body)
    assert all(_COVER not in b for b in body)


def test_any_other_category_is_untouched(monkeypatch):
    """GUARD: only a deposition is cut."""
    _wired(monkeypatch)
    monkeypatch.setattr(se, "_generate", _fake_generate)
    monkeypatch.setattr(se, "verify_summary", lambda *a, **k: _NO_ISSUES)
    source = se._row_source_text("/x.pdf", _row(start=418, end=440, category="13"), False)
    assert source.first_page is None
    assert source.last_page is None
