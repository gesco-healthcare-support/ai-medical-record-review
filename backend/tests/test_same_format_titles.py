"""One document type and one facility for a record's therapy notes of one FORMAT (the senior
reviewer, 2026-12-10: "These three reports are the exact same format, but one of them includes
Concentra as the facility while the other two don't. Also, the titles are different").

The format: services/title_formats.py; the pass: summarize_engine.same_format_titles, run by
consistent_titles when the caller has the record's page text (the Summaries tab and the Word / PDF
export, api/documents.py). Every name, form and record here is synthetic.
"""

import uuid

from sqlalchemy import select

from app.db import get_sessionmaker
from app.models import Document, Job, PageText, Summary, User
from app.services import title_formats
from app.services.summarize_engine import consistent_titles, same_format_titles
from tests.conftest import unique_test_email

# A clinic's dictated-note form: the labels in its header block, and the note under them.
_FORM = "\n".join(
    [
        "Transcription",
        "Patient: SYNTHETIC, PATIENT",
        "Service Date: 02/14/2025",
        "Date of Birth: 01/01/1970",
        "Injury Date: 11/05/2024",
        "Service Location: SAMPLE CLINIC",
        "Employer: SAMPLE EMPLOYER",
        "Claim #: 0000000",
        "Dictator: {author}",
        "Diagnosis: Lumbar strain",
        "Notes: Reason For Visit",
        "Chief Complaint: {complaint}",
    ]
)
# Another clinic's form: other labels.
_OTHER_FORM = "\n".join(
    [
        "DAILY TREATMENT RECORD",
        "Name: SYNTHETIC, PATIENT",
        "Visit #: 4",
        "Therapist: {author}",
        "Region: Lumbar",
        "Pain Level: 5",
        "Modalities: Heat",
        "Exercises: {complaint}",
    ]
)


def _form(author="JOHN DOE, DC", complaint="low back pain", form=_FORM) -> frozenset[str]:
    return title_formats.page_format(form.format(author=author, complaint=complaint))


SAME = _form()


# --- services/title_formats.py --------------------------------------------------------------------


def test_a_pages_format_is_the_labels_in_its_header_block():
    labels = title_formats.page_format(_FORM.format(author="X", complaint="y"))
    assert {"patient", "service date", "service location", "dictator", "claim"} <= labels
    assert "transcription" not in labels  # a heading, not a label
    # A label of more than five words is a sentence that happens to hold a colon.
    assert title_formats.page_format("The patient was told that the plan was: rest") == frozenset()


def test_only_the_header_block_counts():
    """GUARD: labels under the first 30 lines are the note's own and do not make a format."""
    late = "\n" * 30 + "Patient: X\nService Date: Y\nDictator: Z\nClaim: W\nEmployer: V"
    assert title_formats.page_format(late) == frozenset()


def test_two_notes_of_one_form_are_one_format_and_two_forms_are_not():
    assert title_formats.same_format(SAME, _form(author="JANE ROE, DC", complaint="neck pain"))
    assert not title_formats.same_format(SAME, _form(form=_OTHER_FORM))


def test_too_few_labels_or_none_is_no_format():
    few = title_formats.page_format("Patient: X\nDate: Y\nClaim: Z")
    assert not title_formats.same_format(few, few)
    assert not title_formats.same_format(None, SAME)
    assert not title_formats.same_format(frozenset(), SAME)


# --- summarize_engine.same_format_titles ------------------------------------------------------


def test_one_formats_notes_get_one_document_type_and_the_facility():
    """DEMONSTRATES the reported record, as it was shown: three chiropractic notes of one form,
    typed three ways, one of them with the clinic."""
    titles = [
        "JOHN DOE, D.C. CHIROPRACTIC VISIT NOTE.",
        "JANE ROE, D.C. SAMPLE CLINIC. CHIROPRACTIC PROGRESS NOTE.",
        "JOHN DOE, D.C. CHIROPRACTIC REPORT",
        "JOHN DOE, D.C. CHIROPRACTIC VISIT NOTE.",
    ]
    out = same_format_titles(titles, ["5"] * 4, [SAME] * 4)
    assert out == [
        "JOHN DOE, D.C. SAMPLE CLINIC. CHIROPRACTIC VISIT NOTE.",
        "JANE ROE, D.C. SAMPLE CLINIC. CHIROPRACTIC VISIT NOTE.",
        "JOHN DOE, D.C. SAMPLE CLINIC. CHIROPRACTIC VISIT NOTE",
        "JOHN DOE, D.C. SAMPLE CLINIC. CHIROPRACTIC VISIT NOTE.",
    ]


def test_a_tie_goes_to_the_wording_written_with_its_discipline_then_the_first():
    with_discipline = same_format_titles(
        ["JOHN DOE, D.C. PROGRESS NOTE.", "JOHN DOE, D.C. CHIROPRACTIC VISIT NOTE."],
        ["5", "5"],
        [SAME, SAME],
    )
    assert with_discipline == [
        "JOHN DOE, D.C. CHIROPRACTIC VISIT NOTE.",
        "JOHN DOE, D.C. CHIROPRACTIC VISIT NOTE.",
    ]
    first = same_format_titles(
        ["JOHN DOE, D.C. DAILY NOTE.", "JOHN DOE, D.C. TREATMENT NOTE."], ["5", "5"], [SAME, SAME]
    )
    assert first == ["JOHN DOE, D.C. DAILY NOTE.", "JOHN DOE, D.C. DAILY NOTE."]


def test_one_wording_spelled_with_and_without_its_discipline_becomes_one_spelling():
    out = same_format_titles(
        ["JANE ROE, P.T. PROGRESS NOTE.", "JANE ROE, P.T. PHYSICAL THERAPY PROGRESS NOTE."],
        ["5", "5"],
        [SAME, SAME],
    )
    assert out == [
        "JANE ROE, P.T. PHYSICAL THERAPY PROGRESS NOTE.",
        "JANE ROE, P.T. PHYSICAL THERAPY PROGRESS NOTE.",
    ]


def test_another_document_keeps_its_own_type():
    """GUARD: an evaluation, a re-evaluation or a plan of care on the same form is another
    document - only plain visit-note wordings are made one."""
    titles = [
        "JOHN DOE, D.C. CHIROPRACTIC VISIT NOTE.",
        "JOHN DOE, D.C. CHIROPRACTIC EVALUATION.",
        "JOHN DOE, D.C. CHIROPRACTIC RE-EVALUATION.",
        "JOHN DOE, D.C. PLAN OF CARE.",
    ]
    assert same_format_titles(titles, ["5"] * 4, [SAME] * 4) == titles


def test_a_physical_therapy_progress_note_is_not_a_daily_note():
    """GUARD: for physical and occupational therapy the progress note is the periodic
    re-assessment; reviewers kept it apart from the daily notes."""
    titles = [
        "JANE ROE, P.T. DAILY NOTE.",
        "JANE ROE, P.T. DAILY NOTE.",
        "JANE ROE, P.T. PROGRESS NOTE.",
    ]
    assert same_format_titles(titles, ["5"] * 3, [SAME] * 3) == titles


def test_other_forms_disciplines_and_categories_are_left_alone():
    """GUARD: another form, another discipline on the same form, a category 1 note, a title with
    no author and a note whose page was not read are not grouped."""
    other_form = same_format_titles(
        ["JOHN DOE, D.C. VISIT NOTE.", "JOHN DOE, D.C. REPORT."],
        ["5", "5"],
        [SAME, _form(form=_OTHER_FORM)],
    )
    assert other_form == ["JOHN DOE, D.C. VISIT NOTE.", "JOHN DOE, D.C. REPORT."]
    two_disciplines = same_format_titles(
        ["JOHN DOE, D.C. VISIT NOTE.", "JANE ROE, L.AC. TREATMENT NOTE."],
        ["5", "5"],
        [SAME, SAME],
    )
    assert two_disciplines == ["JOHN DOE, D.C. VISIT NOTE.", "JANE ROE, L.AC. TREATMENT NOTE."]
    visits = ["JANE ROE, M.D. OFFICE VISIT.", "JANE ROE, M.D. PROGRESS NOTE."]
    assert same_format_titles(visits, ["1", "1"], [SAME, SAME]) == visits
    # A chiropractor's treating reports filed 1 have a discipline, and are still not this pass's.
    treating = ["JOHN DOE, D.C. VISIT NOTE.", "JOHN DOE, D.C. REPORT."]
    assert same_format_titles(treating, ["1", "1"], [SAME, SAME]) == treating
    no_author = ["SAMPLE CLINIC. CHIROPRACTIC VISIT NOTE.", "SAMPLE CLINIC. CHIROPRACTIC REPORT."]
    assert same_format_titles(no_author, ["5", "5"], [SAME, SAME]) == no_author
    unread = ["JOHN DOE, D.C. VISIT NOTE.", "JOHN DOE, D.C. REPORT."]
    assert same_format_titles(unread, ["5", "5"], [SAME, None]) == unread


def test_a_reviewers_title_is_never_rewritten_and_its_wording_wins():
    titles = [
        "JOHN DOE, D.C. CHIROPRACTIC VISIT NOTE.",
        "JOHN DOE, D.C. CHIROPRACTIC VISIT NOTE.",
        "JOHN DOE, D.C. CHIROPRACTIC TREATMENT NOTE.",
    ]
    out = same_format_titles(titles, ["5"] * 3, [SAME] * 3, locked=[False, False, True])
    assert out == ["JOHN DOE, D.C. CHIROPRACTIC TREATMENT NOTE."] * 3
    # Two reviewer titles that disagree: the first one's wording wins, and neither is rewritten.
    two_reviewers = same_format_titles(
        [
            "JOHN DOE, D.C. CHIROPRACTIC VISIT NOTE.",
            "JOHN DOE, D.C. CHIROPRACTIC TREATMENT NOTE.",
            "JOHN DOE, D.C. CHIROPRACTIC REPORT.",
        ],
        ["5"] * 3,
        [SAME] * 3,
        locked=[True, True, False],
    )
    assert two_reviewers == [
        "JOHN DOE, D.C. CHIROPRACTIC VISIT NOTE.",
        "JOHN DOE, D.C. CHIROPRACTIC TREATMENT NOTE.",
        "JOHN DOE, D.C. CHIROPRACTIC VISIT NOTE.",
    ]


def test_a_reviewers_facility_counts_but_their_title_keeps_none():
    titles = ["JOHN DOE, D.C. SAMPLE CLINIC. VISIT NOTE.", "JOHN DOE, D.C. VISIT NOTE."]
    added = same_format_titles(titles, ["5", "5"], [SAME, SAME], locked=[True, False])
    assert added[1] == "JOHN DOE, D.C. SAMPLE CLINIC. VISIT NOTE."
    kept = same_format_titles(titles, ["5", "5"], [SAME, SAME], locked=[False, True])
    assert kept[1] == "JOHN DOE, D.C. VISIT NOTE."


def test_a_facility_is_added_only_when_the_group_names_one_without_a_digit():
    """GUARD: two facilities named, or a "facility" that is an address, add nothing."""
    two = [
        "JOHN DOE, D.C. SAMPLE CLINIC. VISIT NOTE.",
        "JOHN DOE, D.C. OTHER CLINIC. VISIT NOTE.",
        "JOHN DOE, D.C. VISIT NOTE.",
    ]
    assert same_format_titles(two, ["5"] * 3, [SAME] * 3)[2] == "JOHN DOE, D.C. VISIT NOTE."
    address = ["JOHN DOE, D.C. 100 SAMPLE ROAD. VISIT NOTE.", "JOHN DOE, D.C. VISIT NOTE."]
    assert same_format_titles(address, ["5", "5"], [SAME, SAME])[1] == "JOHN DOE, D.C. VISIT NOTE."


def test_consistent_titles_runs_the_pass_only_with_the_formats():
    """GUARD: a caller without the record's page text (a bundle, a test of the other passes) gets
    the titles every other pass gives, unchanged by this one; the deposition split carries the
    formats through to the rest of the record."""
    # The deposition first: its format must not be read as the first note's.
    titles = ["DEPOSITION OF JOHN DOE", "JOHN DOE, D.C. VISIT NOTE.", "JOHN DOE, D.C. REPORT."]
    categories = ["9", "5", "5"]
    assert consistent_titles(titles, categories) == titles
    assert consistent_titles(titles, categories, None, [None, SAME, SAME]) == [
        "DEPOSITION OF JOHN DOE",
        "JOHN DOE, D.C. VISIT NOTE.",
        "JOHN DOE, D.C. VISIT NOTE.",
    ]


# --- wiring: the Summaries tab and the export ------------------------------------------------


def _record(session, notes: list[tuple[int, str, str]]) -> str:
    """A record with one category 5 summary per ``(page, title, page text)``; its id."""
    user = User(email=unique_test_email(), name="Synthetic", password="x", active=True)
    session.add(user)
    session.flush()
    doc_id = str(uuid.uuid4())
    session.add(
        Document(
            id=doc_id,
            user_id=user.id,
            original_filename="synthetic.pdf",
            stored_path="/nonexistent/synthetic.pdf",
            sha256="0" * 64,
            page_count=max(page for page, _, _ in notes),
        )
    )
    session.flush()
    job = Job(document_id=doc_id, kind="summarize", state="done", model="m", prompt_version="1")
    session.add(job)
    session.flush()
    for idx, (page, title, text) in enumerate(notes):
        session.add(PageText(document_id=doc_id, page=page, text=text, char_count=len(text)))
        session.add(
            Summary(
                document_id=doc_id,
                job_id=job.id,
                idx=idx,
                title=title,
                # One date each: three notes of one author on one date would fold into one entry.
                date=f"02/{10 + page}/2025",
                text="A synthetic note.",
                row_start=page,
                row_end=page,
                row_category="5",
            )
        )
    session.commit()
    return doc_id


_NOTES = [
    (1, "JOHN DOE, D.C. CHIROPRACTIC VISIT NOTE.", _FORM.format(author="A", complaint="b")),
    (2, "JOHN DOE, D.C. CHIROPRACTIC REPORT.", _FORM.format(author="A", complaint="c")),
    (3, "JOHN DOE, D.C. CHIROPRACTIC VISIT NOTE.", _FORM.format(author="A", complaint="d")),
]
_ONE_WORDING = ["JOHN DOE, D.C. CHIROPRACTIC VISIT NOTE."] * 3


def test_the_formats_are_read_from_the_stored_first_pages():
    """In the order the pages are asked for, None for a page not stored."""
    other = _OTHER_FORM.format(author="A", complaint="b")
    with get_sessionmaker()() as session:
        doc_id = _record(
            session, [(1, "A", other), (3, "B", _FORM.format(author="A", complaint="c"))]
        )
        formats = title_formats.first_page_formats(session, doc_id, [3, 1, 9])
    assert formats == [SAME, title_formats.page_format(other), None]
    assert formats[0] != formats[1]
    assert title_formats.first_page_formats(session, doc_id, []) == []


def test_the_summaries_tab_and_the_export_give_one_formats_notes_one_title():
    """DEMONSTRATES the wiring: the tab (`_tab_titles`) and the Word and PDF entries
    (`_record_pass`) both read the record's first pages, so they name the notes alike."""
    from app.api.documents import _record_pass, _tab_titles

    with get_sessionmaker()() as session:
        document = session.get(Document, _record(session, _NOTES))
        assert document is not None
        summaries = sorted(document.summaries, key=lambda s: s.idx)
        shown = _tab_titles(document)
        entries = _record_pass(
            [{"summaryTitle": s.title, "summaryDate": s.date} for s in summaries],
            summaries,
            "summaryTitle",
        )
    assert [shown[s] for s in summaries] == _ONE_WORDING
    assert [e["summaryTitle"] for e in entries] == _ONE_WORDING
    with get_sessionmaker()() as session:
        stored = session.scalars(select(Summary.title).where(Summary.document_id == document.id))
        assert "JOHN DOE, D.C. CHIROPRACTIC REPORT." in list(stored)  # nothing written back
