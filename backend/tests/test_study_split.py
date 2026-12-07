"""A page that reports several diagnostic studies is summarized once per study, even on one date.

The senior reviewer, 2026-12-04: a radiology report with X-rays of three body parts, each with its
own impression, all taken on one day, came out as ONE summary - the visit split (#581) cuts a page
only where the date changes. A diagnostic study (category 3) now marks each STUDY with its date and
its name; the body is cut wherever either changes, and each study is titled for itself, keeping the
page's author and facility.

Synthetic data only: no model, no OCR. The model's replies are stubs carrying study marks.
"""

import uuid

import pytest
from sqlalchemy import select

from app.auth.password import MrrPasswordHelper
from app.db import get_sessionmaker
from app.models import Document, Job, ReviewRow, Summary, User
from app.services import bundles, jobs
from app.services import summarize_engine as se
from app.worker.tasks import summarize_document
from tests.conftest import unique_test_email

_NO_ISSUES = {"fixed_text": "", "issues": [], "ok": True}
_PAGE_TITLE = (
    "JANE ROE, M.D. ACME IMAGING. X-RAYS OF THE RIGHT SHOULDER, LUMBAR SPINE AND RIGHT FOOT"
)
_SHOULDER = "X-RAY OF THE RIGHT SHOULDER"
_LUMBAR = "X-RAY OF THE LUMBAR SPINE"
_FOOT = "X-RAY OF THE RIGHT FOOT"

# Three studies of one date, as the reviewer's page reported them.
_THREE_OF_ONE_DATE = (
    f"STUDY: 06/19/2025 | {_SHOULDER}\n**Impression**: No acute fracture or dislocation.\n"
    f"STUDY: 06/19/2025 | {_LUMBAR}\n**Impression**: Mild degenerative disc disease at L4-L5.\n"
    f"STUDY: 06/19/2025 | {_FOOT}\n**Impression**: Normal.\n"
)


def _row(**over):
    row = {
        "start": 19,
        "end": 19,
        "category": "3",
        "date": "06/19/2025",
        "injury_date": "-",
        "flag": "",
        "title": "Radiology Consultation",
    }
    row.update(over)
    return row


def _clean_report(pages):
    listed = sorted({int(p) for p in pages})
    return {"pages": len(listed), "errored": [], "blank": []}


def _stub_model(monkeypatch, body, audit=None, title=_PAGE_TITLE):
    """OCR, page images and both model calls stubbed: the body call answers ``body``, the title
    call ``title``."""
    calls = []

    def fake_generate(model, system_msg, contents, temperature, max_output_tokens=None):
        calls.append(system_msg)
        if system_msg == se.TITLE_PROMPT:
            return title, False
        return body, False

    monkeypatch.setattr(
        se,
        "extract_pages_with_report",
        lambda path, pages, mark_pages=False, **_kw: ("OCR text", _clean_report(pages)),
    )
    monkeypatch.setattr(se, "page_image_parts", lambda *a, **k: [])
    monkeypatch.setattr(se, "_generate", fake_generate)
    monkeypatch.setattr(se, "verify_summary", audit or (lambda *a, **k: _NO_ISSUES))
    return calls


# ---------------------------------------------------------------------------------------------
# split_studies: cutting a marked body
# ---------------------------------------------------------------------------------------------


def test_three_studies_of_one_date_are_three_studies_in_the_order_written():
    """DEMONSTRATES the reviewer's report: one date, three studies, three parts."""
    studies = se.split_studies(_THREE_OF_ONE_DATE, "06/19/2025")

    assert studies == [
        ("06/19/2025", _SHOULDER, "**Impression**: No acute fracture or dislocation."),
        ("06/19/2025", _LUMBAR, "**Impression**: Mild degenerative disc disease at L4-L5."),
        ("06/19/2025", _FOOT, "**Impression**: Normal."),
    ]


def test_studies_are_in_date_order_and_one_dates_studies_in_the_order_written():
    body = (
        f"STUDY: 06/19/2025 | {_FOOT}\nC\n"
        "STUDY: 03/02/2024 | MRI OF THE LUMBAR SPINE\nA\n"
        f"STUDY: 06/19/2025 | {_SHOULDER}\nD\n"
    )

    assert [name for _, name, _ in se.split_studies(body, "06/19/2025")] == [
        "MRI OF THE LUMBAR SPINE",
        _FOOT,
        _SHOULDER,
    ]


def test_one_study_marked_twice_is_that_study_once():
    """The date AND the study make a study separate: two marks naming both alike are one."""
    body = (
        f"STUDY: 06/19/2025 | {_SHOULDER}\nA\n**STUDY: 6/19/25 | X-ray of the right shoulder**\nB"
    )

    assert se.split_studies(body, "06/19/2025") == []


def test_marks_of_one_date_that_name_no_study_are_one_study_as_before():
    """GUARD: a study that still marks a VISIT, the way every one did before this change, splits by
    date exactly as it did - two marks of one date are one."""
    assert se.split_studies("VISIT: 06/12/2026\nA\nVISIT: 6/12/26\nB", "06/12/2026") == []
    assert se.split_studies("VISIT: 07/15/2025\nA\nVISIT: 02/04/2026\nB") == [
        ("07/15/2025", "", "A"),
        ("02/04/2026", "", "B"),
    ]


def test_a_studys_name_and_its_summary_on_one_line_are_told_apart():
    body = (
        f"**STUDY: 06/19/2025 | {_SHOULDER}**\n**Impression**: A.\n"
        f"`STUDY: 06/19/2025 | {_LUMBAR}` **Impression**: B.\n"
        "- STUDY: 06/19/2025 - X-RAY OF THE RIGHT FOOT\n**Impression**: C.\n"
    )

    assert se.split_studies(body, "06/19/2025") == [
        ("06/19/2025", _SHOULDER, "**Impression**: A."),
        ("06/19/2025", _LUMBAR, "**Impression**: B."),
        ("06/19/2025", _FOOT, "**Impression**: C."),
    ]


@pytest.mark.parametrize(
    ("after_the_date", "kept"),
    [
        (" **Impression**: no name here.", "**Impression**: no name here."),
        (" | " + "X" * 151, "X" * 151),
        (" | 123", "123"),
    ],
    ids=["summary text", "too long for a name", "no letter"],
)
def test_text_that_cannot_be_a_name_is_kept_as_the_studys_own_text(after_the_date, kept):
    """Nothing the model wrote is dropped: what is not a name stays the study's text."""
    body = f"STUDY: 03/02/2024 | {_FOOT}\nA\nSTUDY: 06/19/2025{after_the_date}\nB"

    assert se.split_studies(body, "06/19/2025") == [
        ("03/02/2024", _FOOT, "A"),
        ("06/19/2025", "", f"{kept} B"),
    ]


@pytest.mark.parametrize(
    "body",
    [
        "**Impression**: Normal.",
        f"STUDY: 06/19/2025 | {_SHOULDER}\n**Impression**: Normal.",
        f"STUDY: 06/19/2025 | {_SHOULDER}\nA\nSTUDY: 06/19/2025 | {_FOOT}\n",
    ],
    ids=["no mark", "one mark", "a mark with no text"],
)
def test_fewer_than_two_studies_is_not_a_split(body):
    assert se.split_studies(body, "06/19/2025") == []


def test_a_lone_mark_is_removed_with_its_name():
    stripped = se.strip_study_lines(f"STUDY: 06/19/2025 | {_SHOULDER}\n**Impression**: Normal.")

    assert "STUDY" not in stripped
    assert _SHOULDER not in stripped
    assert stripped.strip() == "**Impression**: Normal."


# ---------------------------------------------------------------------------------------------
# Each study's title
# ---------------------------------------------------------------------------------------------


def test_each_study_keeps_the_pages_author_and_facility_and_takes_its_own_name():
    names = [_SHOULDER, _LUMBAR, _FOOT]

    assert se._study_title(_PAGE_TITLE, _LUMBAR, names) == (
        "JANE ROE, M.D. ACME IMAGING. X-RAY OF THE LUMBAR SPINE"
    )


def test_a_heading_that_listed_the_studies_one_by_one_keeps_none_of_the_others():
    title = f"ACME IMAGING. {_SHOULDER}. {_LUMBAR}"

    assert se._study_title(title, _LUMBAR, [_SHOULDER, _LUMBAR]) == f"ACME IMAGING. {_LUMBAR}"
    assert se._study_title(title, _SHOULDER, [_SHOULDER, _LUMBAR]) == f"ACME IMAGING. {_SHOULDER}"


def test_a_heading_of_the_study_alone_becomes_the_studys_name():
    assert se._study_title("X-RAYS", _FOOT, [_FOOT, _SHOULDER]) == _FOOT


def test_a_study_with_no_name_keeps_the_pages_heading():
    assert se._study_title(_PAGE_TITLE, "", [_SHOULDER, ""]) == _PAGE_TITLE


# ---------------------------------------------------------------------------------------------
# What the model is told
# ---------------------------------------------------------------------------------------------


def test_a_diagnostic_study_is_told_to_mark_each_study_even_on_one_date():
    told = se.build_preamble("3")

    assert se.STUDY_MARKER in told
    assert "EVEN WHEN THEY SHARE A DATE" in told
    assert "a prior study it compares with" in told
    assert se.writes_studies("3")


def test_therapy_notes_are_still_told_to_mark_visits_by_date():
    """GUARD: only a diagnostic study is split per study."""
    told = se.build_preamble("5")

    assert se.VISIT_MARKER in told
    assert se.STUDY_MARKER not in told
    assert not se.writes_studies("5")


# ---------------------------------------------------------------------------------------------
# summarize_row: one output per study
# ---------------------------------------------------------------------------------------------


def test_a_page_of_three_studies_of_one_date_summarizes_as_three_titled_summaries(monkeypatch):
    """DEMONSTRATES the fix end to end: three summaries of one date, each under its own study."""
    calls = _stub_model(monkeypatch, _THREE_OF_ONE_DATE)

    output = se.summarize_row("/x.pdf", _row(), prompt="P", verify=False)
    studies = se.visit_outputs(output)

    assert [study["summaryDate"] for study in studies] == ["06/19/2025"] * 3
    assert [study["summaryTitle"] for study in studies] == [
        f"JANE ROE, M.D. ACME IMAGING. {name} [Diagnostic Study] (Pages 19-19)"
        for name in (_SHOULDER, _LUMBAR, _FOOT)
    ]
    assert studies[0]["summaryText"] == "**Impression**: No acute fracture or dislocation."
    assert studies[2]["summaryText"] == "**Impression**: Normal."
    assert all("STUDY" not in study["summaryText"] for study in studies)
    assert output["summaryTitle"] == studies[0]["summaryTitle"]
    assert any(se.STUDY_MARKER in system for system in calls if system != se.TITLE_PROMPT)


def test_a_one_study_page_keeps_the_pages_heading_and_loses_the_mark(monkeypatch):
    _stub_model(monkeypatch, f"STUDY: 06/19/2025 | {_SHOULDER}\n**Impression**: Normal.")

    output = se.summarize_row("/x.pdf", _row(), prompt="P", verify=False)

    assert "visits" not in output
    assert output["summaryTitle"] == f"{_PAGE_TITLE} [Diagnostic Study] (Pages 19-19)"
    assert output["summaryText"] == "**Impression**: Normal."


def test_each_study_is_audited_for_itself_and_keeps_its_own_title_correction(monkeypatch):
    """Each study's audit is told its date AND its study, reads its own title, and its correction
    of that title is its own - not the first study's."""
    audits = []

    def audit(model, source, summary, title=None, document_date=None, **kwargs):
        audits.append((title, kwargs.get("visit_date"), kwargs.get("visit_study")))
        return {
            "fixed_text": summary,
            "fixed_title": title.replace("ACME IMAGING", "ACME IMAGING CENTER"),
            "issues": [{"type": "unsupported", "detail": "facility"}],
            "ok": True,
        }

    _stub_model(monkeypatch, _THREE_OF_ONE_DATE, audit=audit)

    studies = se.visit_outputs(se.summarize_row("/x.pdf", _row(), prompt="P", verify=True))

    assert audits == [
        (f"JANE ROE, M.D. ACME IMAGING. {name}", "06/19/2025", name)
        for name in (_SHOULDER, _LUMBAR, _FOOT)
    ]
    assert [study["verifiedTitle"] for study in studies] == [
        f"JANE ROE, M.D. ACME IMAGING CENTER. {name} [Diagnostic Study] (Pages 19-19)"
        for name in (_SHOULDER, _LUMBAR, _FOOT)
    ]


def test_a_therapy_page_of_one_date_is_still_one_summary(monkeypatch):
    """GUARD: a therapy sheet's marks of one date are one visit, whatever follows the date."""
    _stub_model(
        monkeypatch,
        "VISIT: 06/12/2026 | PHYSICAL THERAPY\nA.\nVISIT: 06/12/2026 | MASSAGE\nB.\n",
        title="JANE ROE, P.T. ACME THERAPY. TREATMENT NOTE",
    )

    output = se.summarize_row("/x.pdf", _row(category="5"), prompt="P", verify=False)

    assert "visits" not in output


# ---------------------------------------------------------------------------------------------
# The worker stores them; the bundle cover lists them
# ---------------------------------------------------------------------------------------------


def _make_doc() -> str:
    with get_sessionmaker()() as session:
        user = User(
            email=unique_test_email(),
            name="Studies",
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
            page_count=2,
        )
        session.add(document)
        session.flush()
        for idx, page in enumerate((1, 2)):
            session.add(
                ReviewRow(
                    document_id=document.id,
                    idx=idx,
                    start=page,
                    end=page,
                    category="3",
                    title="Radiology Consultation",
                    date="06/19/2025",
                    injury_date="-",
                    flag="-",
                    include=True,
                )
            )
        session.commit()
        return document.id


def _stored(doc_id):
    with get_sessionmaker()() as session:
        return session.scalars(
            select(Summary).where(Summary.document_id == doc_id).order_by(Summary.idx)
        ).all()


def test_the_worker_stores_each_study_with_its_own_title(monkeypatch):
    _stub_model(monkeypatch, _THREE_OF_ONE_DATE)
    doc_id = _make_doc()
    with get_sessionmaker()() as session:
        job_id = jobs.create_job(session, doc_id, "summarize", model="m", prompt_version="1").id

    summarize_document(job_id)

    with get_sessionmaker()() as session:
        job = session.get(Job, job_id)
        assert job is not None
        assert job.state == "done"
    stored = _stored(doc_id)
    assert [(s.row_start, s.part, s.date) for s in stored] == [
        (1, 0, "06/19/2025"),
        (1, 1, "06/19/2025"),
        (1, 2, "06/19/2025"),
        (2, 0, "06/19/2025"),
        (2, 1, "06/19/2025"),
        (2, 2, "06/19/2025"),
    ]
    assert [s.title.split(". ")[-1] for s in stored[:3]] == [
        f"{name} [Diagnostic Study] (Pages 1-1)" for name in (_SHOULDER, _LUMBAR, _FOOT)
    ]


def test_the_bundle_cover_lists_each_study_of_a_page_under_its_own_title(monkeypatch):
    """One line per study: one line for the page would name the first study and hide the others."""
    from app.api.documents import _delivered_entries

    _stub_model(monkeypatch, _THREE_OF_ONE_DATE)
    doc_id = _make_doc()
    with get_sessionmaker()() as session:
        job_id = jobs.create_job(session, doc_id, "summarize", model="m", prompt_version="1").id
    summarize_document(job_id)

    with get_sessionmaker()() as session:
        document = session.get(Document, doc_id)
        assert document is not None
        delivered = _delivered_entries(session, document)

    assert [title for _, title in delivered[1]] == [
        f"JANE ROE, M.D. ACME IMAGING. {name}" for name in (_SHOULDER, _LUMBAR, _FOOT)
    ]
    rows = [{"start": 1, "end": 1, "date": "06/19/2025", "title": "-"}]
    assert [report for _, _, report in bundles.cover_entries(rows, delivered)] == [
        _SHOULDER,
        _LUMBAR,
        _FOOT,
    ]
