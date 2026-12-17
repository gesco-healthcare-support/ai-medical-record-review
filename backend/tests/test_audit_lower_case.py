"""The audit's rewrite never ships in lower case where the draft was cased normally.

The senior reviewer's error log, 2026-12-17, on our model: a deposition's whole summary "in lower
case, including names, places and the start of each sentence ... possibly from the AI check's
correction". Measured read-only on the live box (Gemini) the same day: the audit wrote 84 of 10,676
rewrites in lower case and only 2 of 18,196 drafts were; reviewers had shipped 15 of the 84 as they
came. Both models: the guard sits with the audit's other guards in `summarize_engine`. Synthetic text.
"""

import pytest

from app.services import summarize_engine as se

_DRAFT = (
    "**Subjective**: The patient reports pain in the left knee since the fall at work. She rates it "
    "six of ten. **Objective**: Range of motion is reduced. There is tenderness over the medial "
    "joint line. Strength is four of five. **Plan**: Physical therapy twice a week. Follow up in four "
    "weeks with Dr. Roe. Work status is modified duty."
)
_LOWER = _DRAFT.replace("The patient", "the patient").replace("She rates", "she rates")
_LOWER = (
    _LOWER.replace("Range of", "range of")
    .replace("There is", "there is")
    .replace("Physical", "physical")
    .replace("Follow up", "follow up")
    .replace("Strength is", "strength is")
    .replace("Work status", "work status")
)
_NO_CAPITALS = "".join(
    part if part.startswith("**") else part.lower() for part in _DRAFT.split("**")
)


def test_a_lower_case_rewrite_is_detected():
    """DEMONSTRATES the test itself: sentences starting lower, or no capital at all."""
    assert se._lower_case(_LOWER) is True
    assert se._lower_case(_DRAFT.lower()) is True
    assert se._lower_case(_DRAFT) is False


@pytest.mark.parametrize(
    "body",
    [
        "",
        "Short. Body. Here.",
        "one sentence only, in lower case, but far too short to judge at all.",
    ],
)
def test_a_body_too_short_is_not_judged(body):
    """GUARD: under three sentences or 200 letters, nothing is decided."""
    assert se._lower_case(body) is None


def test_one_lower_case_sentence_in_a_cased_body_is_normal():
    """GUARD: a body whose sentences mostly start with a capital is cased normally (a sentence can
    open on "mg" or an "e.g.")."""
    body = _DRAFT.replace("She rates", "she rates")
    assert se._lower_case(body) is False


def test_the_bold_labels_are_not_read():
    """GUARD: the labels are capitalised whatever the body does, so a lower-case body under capital
    labels is still lower case, and they do not make a short body long enough to judge."""
    assert se._lower_case(_LOWER) is True
    assert "**Plan**" in _LOWER
    short = (
        "**"
        + "Long Heading Words " * 12
        + "**: "
        + "the knee hurts. it is better. pain is low. sleep is poor."
    )
    assert se._lower_case(short) is None


def test_three_lower_sentences_in_five_are_not_lower_case():
    """GUARD: four in five sentences must start lower; three in five is a cased body with a few
    sentences opening on a unit or an abbreviation."""
    body = (
        "The patient reports knee pain after the fall at work last month. mg doses were reduced "
        "this week. She walks with a cane at home and at work. x-rays were reviewed today. ml "
        "amounts of fluid were drawn from the joint without difficulty. Return in two weeks."
    )
    assert se._lower_case(body) is False


@pytest.mark.parametrize(
    ("raw", "fixed", "lost"),
    [
        (_DRAFT, _LOWER, True),
        (_DRAFT, _DRAFT.lower(), True),
        (_DRAFT, _DRAFT, False),
        (_LOWER, _LOWER, False),
        (_DRAFT, "Too short.", False),
    ],
)
def test_a_rewrite_lost_its_capitals_only_against_a_cased_draft(raw, fixed, lost):
    """DEMONSTRATES and GUARDS: only a rewrite of a normally cased draft counts; a draft already in
    lower case leaves nothing to keep."""
    assert se._lost_its_capitals(raw, fixed) is lost


def _summarize(monkeypatch, fixed_text):
    monkeypatch.setattr(
        se,
        "extract_pages_with_report",
        lambda path, pages, mark_pages=False, **_kw: (
            "source text",
            {"pages": list(pages), "errored": [], "blank": []},
        ),
    )

    def fake_generate(model, system_msg, user_text, temperature, max_output_tokens=None):
        return ("JANE ROE, M.D. PROGRESS NOTE" if system_msg == se.TITLE_PROMPT else _DRAFT), False

    monkeypatch.setattr(se, "_generate", fake_generate)
    monkeypatch.setattr(
        se,
        "verify_summary",
        lambda *a, **k: {
            "fixed_text": fixed_text,
            "fixed_title": None,
            "issues": [{"type": "unsupported", "detail": "a phrase"}],
            "ok": True,
        },
    )
    row = {
        "start": 1,
        "end": 2,
        "category": "1",
        "date": "01/02/2026",
        "injury_date": "-",
        "flag": "",
    }
    return se.summarize_row("/x.pdf", row, prompt="P", verify=True)


def test_a_lower_case_rewrite_ships_the_draft_and_keeps_the_issues(monkeypatch, caplog):
    """DEMONSTRATES end to end: the draft ships, the issues are stored, the line is logged."""
    out = _summarize(monkeypatch, _LOWER)
    assert out["verifiedText"] is None
    assert out["verifyIssues"]
    assert "wrote the body in lower case" in caplog.text


def test_a_cased_rewrite_still_ships(monkeypatch):
    """GUARD: a rewrite that keeps its capitals is the audit's correction, as before."""
    rewrite = _DRAFT.replace("four weeks", "three weeks")
    out = _summarize(monkeypatch, rewrite)
    assert out["verifiedText"] is not None
    assert "three weeks" in out["verifiedText"]
