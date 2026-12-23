"""The title prompt names the signer, the facility and the full heading.

Item 5 of the senior reviewer's changelog of 2026-12-22 ("Build titles in the standard format"),
with the title rows of his 12-18 and 12-21 logs. The format itself was already right; what the
model got wrong was WHICH name, WHICH place and HOW MUCH of the heading:

- an ECG titled with the patient's name as the author, and a laboratory report with the
  laboratory's director;
- a consultation whose facility was a specialty, and Concentra visits whose facility was the site
  code in the page header ("0319 PHOENIX METRO CENTER", "LAX 8TH STREET");
- a heading that runs over two lines, cut to its second line;
- an epidural injection titled "PROCEDURE NOTE" and a nerve study titled "EXTREMITIES";
- a laboratory report titled with the test it reports, and another "LABORATORY REPORT";
- a Request for Authorization carrying the state form's code in its title.

Pinned by operative words rather than whole sentences, so wording can be tuned, but a rule cannot
be deleted silently.
"""

from app.services.summarize_engine import TITLE_PROMPT


# --- DEMONSTRATES: which name is the author -----------------------------------------------------


def test_the_patient_is_never_the_author():
    assert "never the PATIENT" in TITLE_PROMPT


def test_a_laboratorys_director_is_never_the_author():
    # A laboratory prints its medical director on every report it issues; he conducted nothing.
    assert "laboratory director or medical director" in TITLE_PROMPT
    assert "prints on every report it issues" in TITLE_PROMPT


def test_the_referring_provider_is_still_excluded():
    # GUARD: the rule this one sits beside.
    assert "Never the referring provider" in TITLE_PROMPT


# --- DEMONSTRATES: which place is the facility --------------------------------------------------


def test_a_specialty_is_not_a_facility():
    assert "A SPECIALTY is not a facility" in TITLE_PROMPT
    assert "name what the provider practises, not where" in TITLE_PROMPT


def test_a_site_code_is_not_a_facility():
    # "0319 Phoenix Metro Center" is the site code in the page header, not the facility; so are
    # "CMC-COMMERCE", "LAX 8TH STREET" and "CONCENTRA. 8TH ST".
    assert "site or clinic CODE" in TITLE_PROMPT
    assert "which of its offices this is" in TITLE_PROMPT
    assert "Write the chain's name on its own" in TITLE_PROMPT


def test_the_address_and_the_vendor_stamp_rules_are_still_there():
    # GUARD: two rules the facility paragraph already carried.
    assert "never its street address, suite, city, state, ZIP code" in TITLE_PROMPT
    assert "A stamp added to the photocopy afterwards is NOT the facility" in TITLE_PROMPT


# --- DEMONSTRATES: how much of the heading ------------------------------------------------------


def test_a_heading_that_runs_over_two_lines_is_one_heading():
    assert "runs onto a second line" in TITLE_PROMPT
    # What the rule SAYS about that second line: a mutation that flipped it to "is no part of it"
    # passed while this asserted only that the case was mentioned.
    assert "second line is part of it" in TITLE_PROMPT
    assert "PERMANENT AND STATIONARY" in TITLE_PROMPT
    assert "Do not shorten a heading" in TITLE_PROMPT


def test_a_section_label_is_not_a_heading():
    # "WC RECHECK", "WC PAYOR NOTE", "THERAPY APPOINTMENT DETAIL" and "CLINICAL SUMMARY" are
    # labels printed inside a Concentra chart, not the document's own heading.
    assert "section label printed inside the document in place of its heading" in TITLE_PROMPT


def test_a_form_code_is_not_part_of_the_title():
    assert "form's CODE or number is not part of its title" in TITLE_PROMPT
    assert "DWC FORM RFA" in TITLE_PROMPT


# --- DEMONSTRATES: a procedure and a laboratory report ------------------------------------------


def test_a_procedure_is_titled_for_the_procedure():
    assert "For a PROCEDURE, name the procedure the document performs" in TITLE_PROMPT
    assert "with its side and level" in TITLE_PROMPT
    assert '"PROCEDURE NOTE"' in TITLE_PROMPT


def test_a_laboratory_report_is_titled_lab_results():
    assert "titled LAB RESULTS" in TITLE_PROMPT
    assert "printed with their reference ranges" in TITLE_PROMPT
    # The two wrong titles the reviewer reported, both named AND forbidden: a mutation that turned
    # "and never" into "but" left both names in place and passed.
    assert "the name of a test or panel, and never " in TITLE_PROMPT
    assert '"LABORATORY REPORT"' in TITLE_PROMPT


def test_the_diagnostic_study_form_is_still_there():
    # GUARD: a study is still named by modality, side and body part - "EXTREMITIES" was a study
    # title stripped back to its body part, and this is the rule that forbids it.
    assert "<MODALITY> OF THE <SIDE IF STATED> <BODY PART>" in TITLE_PROMPT
    assert "EMG/NCS OF THE UPPER EXTREMITIES" in TITLE_PROMPT


def test_the_deposition_form_is_still_there():
    # GUARD: a deposition is titled for its deponent, with no author and no facility.
    assert "DEPOSITION OF <NAME>" in TITLE_PROMPT
    assert "court reporting service on the cover page " in TITLE_PROMPT


def test_an_absent_element_is_still_left_out():
    # GUARD: the rule that keeps a placeholder out of a title.
    assert '"UNKNOWN", "UNSPECIFIED", or any placeholder' in TITLE_PROMPT


def test_the_line_is_still_one_line_of_capitals():
    # GUARD: the shape every downstream pass assumes.
    assert "AUTHOR, CREDENTIALS. FACILITY. DOCUMENT TYPE." in TITLE_PROMPT
    assert "WHOLE line in capital letters" in TITLE_PROMPT
    assert "HARD LIMIT: at most 150 characters" in TITLE_PROMPT
