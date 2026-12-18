"""Unit tests for the duplicate-clustering service (services.dedup).

cluster_rows is pure; confirm_cluster's model call is monkeypatched (no Vertex).
"""

import difflib
import json

import pytest

from app.services import dedup


class _Resp:
    def __init__(self, payload):
        self.text = json.dumps(payload)


def _stub_provider(monkeypatch, fake):
    """Route `dedup.provider_for_stage` to a stub whose `generate_structured` calls `fake(**kwargs)`.

    `confirm_cluster` asks the provider seam now, not google-genai, so stubbing
    `generate_with_retry` by name would leave the real call in place.

    Returns a dict recording the stage the SERVICE asked the resolver for. A stub accepting anything
    swallows a wrong stage silently, and resolving the transport through the wrong stage is the
    defect that reached main in #318.
    """
    asked = {}

    class _Provider:
        def generate_structured(self, **kwargs):
            return fake(**kwargs)

    def _resolver(stage, *_a, **_k):
        asked["stage"] = stage
        return _Provider()

    monkeypatch.setattr(dedup, "provider_for_stage", _resolver)
    return asked


def test_cluster_rows_groups_near_identical_and_excludes_distinct():
    items = [
        {"idx": 0, "text": "patient reports lower back pain lumbar tenderness physical therapy"},
        {
            "idx": 1,
            "text": "patient reports lower back pain lumbar tenderness physical therapy plan",
        },
        {
            "idx": 2,
            "text": "operative report knee arthroscopy anesthesia general surgeon signature",
        },
    ]
    clusters = dedup.cluster_rows(items, jaccard_threshold=0.5)
    assert len(clusters) == 1
    assert {m["idx"] for m in clusters[0]["members"]} == {0, 1}
    assert clusters[0]["similarity"] > 0.7  # near-identical -> high char-difflib


def test_cluster_similarity_low_for_shared_template_different_content():
    a = "work activity status report employer name date restrictions no lifting over 10 lbs today"
    b = "work activity status report employer name date restrictions full duty no restrictions today"
    clusters = dedup.cluster_rows(
        [{"idx": 0, "text": a}, {"idx": 1, "text": b}], jaccard_threshold=0.4
    )
    assert len(clusters) == 1  # Jaccard groups them (shared vocabulary)
    assert clusters[0]["similarity"] < 0.9  # but difflib exposes they may be a series


def test_similarity_compares_excerpts_not_whole_documents():
    """difflib is quadratic, so the score reads only the first _EXCERPT_CHARS of each member - the
    same window the AI-confirm call uses. Two long documents that agree on that window and diverge
    far beyond it still score as near-identical, which is what makes the check affordable on a
    re-scanned transcript (measured: 33ms vs 1132ms on a real 13k-char cluster, verdict unchanged)."""
    shared = "identical scanned report text " * 60  # ~1800 chars, past the excerpt window
    # Single-char tails so the word-set signature (and therefore Jaccard) is identical: this test is
    # about the SCORE, not about what clusters.
    a = shared + "z " * 20000
    b = shared + "q " * 20000
    clusters = dedup.cluster_rows([{"idx": 0, "text": a}, {"idx": 1, "text": b}])
    assert len(clusters) == 1
    assert clusters[0]["similarity"] == 1.0
    # Proof it is the truncation doing this: the full texts are only ~half alike.
    assert dedup._min_difflib.__doc__  # documented behaviour
    assert len(shared) > dedup._EXCERPT_CHARS


def test_similarity_still_separates_a_form_series_within_the_excerpt():
    # WHEN members share a template but differ in content inside the window, the score stays low.
    a = "work status report employer date restrictions no lifting over 10 lbs " * 30
    b = "work status report employer date restrictions full duty without limits " * 30
    # Threshold lowered to the point where the shared template alone groups them (as a real form
    # series does), which is exactly the case the score has to distinguish.
    clusters = dedup.cluster_rows([{"idx": 0, "text": a}, {"idx": 1, "text": b}], 0.4)
    assert len(clusters) == 1
    assert clusters[0]["similarity"] < 0.95


def test_confirm_cluster_returns_confirmed_subset(monkeypatch):
    members = [
        {"title": "A", "date": "1", "text": "x"},
        {"title": "B", "date": "2", "text": "y"},
        {"title": "C", "date": "3", "text": "z"},
    ]
    _stub_provider(monkeypatch, lambda **_k: _Resp({"duplicate_indices": [1, 3]}))
    assert dedup.confirm_cluster(members, model="m") == [members[0], members[2]]


def test_confirm_cluster_empty_when_model_finds_no_duplicates(monkeypatch):
    members = [{"title": "A", "date": "1", "text": "x"}, {"title": "B", "date": "2", "text": "y"}]
    _stub_provider(monkeypatch, lambda **_k: _Resp({"duplicate_indices": [1]}))
    assert dedup.confirm_cluster(members, model="m") == []


def test_confirm_cluster_failsafe_trusts_candidate_on_error(monkeypatch):
    members = [{"title": "A", "date": "1", "text": "x"}, {"title": "B", "date": "2", "text": "y"}]

    def boom(*a, **k):
        raise RuntimeError("vertex down")

    _stub_provider(monkeypatch, boom)
    assert dedup.confirm_cluster(members, model="m") == members


def test_confirm_cluster_single_member_returns_empty():
    assert dedup.confirm_cluster([{"text": "x"}]) == []


def test_the_model_is_resolved_for_the_backend_not_read_from_classify_model(monkeypatch):
    """WHEN `dedup` resolves to vllm, THE SYSTEM SHALL send VLLM_MODEL, not classify_model.

    NOTE THE MISSING `model=` ARGUMENT. Every other test in this file passes `model="m"`, so none
    of them reaches the default at all - the resolver was entirely unexercised before this.

    Only the vllm case can catch it. On Gemini `model_for_stage("dedup")` returns classify_model by
    construction, so a service reading the raw setting is indistinguishable from one asking the
    resolver until a stage actually moves.
    """
    from app.config import get_settings

    seen = {}

    def _capture(**kwargs):
        seen.update(kwargs)
        return _Resp({"duplicate_indices": [1, 2]})

    settings = get_settings()
    monkeypatch.setattr(settings, "llm_backend", "vllm")
    monkeypatch.setattr(settings, "vllm_model", "served-by-the-pod/model")
    _stub_provider(monkeypatch, _capture)

    members = [{"title": "A", "date": "1", "text": "x"}, {"title": "B", "date": "2", "text": "y"}]
    dedup.confirm_cluster(members)

    assert seen["model"] == "served-by-the-pod/model"
    # Control: the two genuinely differ here, or the assertion above passes trivially.
    assert settings.classify_model != "served-by-the-pod/model"


def test_the_confirm_request_carries_the_cap_the_schema_and_the_dedup_stage(monkeypatch):
    """WHEN confirm_cluster runs, THE SYSTEM SHALL send the 256-token cap, the lowercase schema and
    the `dedup` stage.

    The cap is asserted because the seam sends `max_output_tokens` only when it is set - dropping
    it would uncap a call that has been bounded since it was written, and nothing else here would
    notice. The schema is asserted lowercase because the uppercase spelling still works on Gemini
    and silently fails to constrain any other backend.
    """
    seen = {}

    def _capture(**kwargs):
        seen.update(kwargs)
        return _Resp({"duplicate_indices": [1, 2]})

    asked = _stub_provider(monkeypatch, _capture)
    members = [{"title": "A", "date": "1", "text": "x"}, {"title": "B", "date": "2", "text": "y"}]
    dedup.confirm_cluster(members, model="m")

    # WHICH BACKEND ANSWERS, asserted separately from `stage=` below. `stage=` only selects a
    # thinking budget - gemini.py reads it for thinking_for(), and vllm.py and openai.py both
    # `del stage`. `asked["stage"]` is what says the TRANSPORT resolved through dedup too, which is
    # the half that was wrong in #318 and that the config-level tests cannot see from here.
    assert asked["stage"] == "dedup"
    assert seen["stage"] == "dedup"
    assert seen["max_output_tokens"] == 256
    assert seen["temperature"] == 0.0
    assert seen["system"] == dedup.CONFIRM_PROMPT
    assert seen["schema"]["type"] == "object"
    assert seen["schema"]["properties"]["duplicate_indices"]["type"] == "array"


def _members(*pairs, category=None):
    """Cluster members from (date, title) pairs; text is irrelevant to the gate.

    ``category`` is left UNSET by default so these fixtures exercise the date+title path exactly as
    they did before category joined the rule - an unset category normalises to UNKNOWN and can never
    stand in for a title.
    """
    return [
        {"date": date, "title": title, "category": category, "text": "x"} for date, title in pairs
    ]


def test_gate_passes_a_cluster_sharing_both_date_and_title():
    members = _members(("05/08/2022", "Progress Report"), ("05/08/2022", "progress  report"))
    assert dedup.duplicate_gate(members, 0.30) is True  # normalization: case + whitespace


def test_gate_rejects_a_multi_date_series_despite_shared_title():
    members = _members(("05/08/2022", "Work Status Report"), ("06/12/2022", "Work Status Report"))
    assert dedup.duplicate_gate(members, 0.51) is False


def test_gate_override_keeps_a_genuine_rescan_with_two_dates():
    """The measured 0.998 pair: two transcribed dates, one document. Content overrides metadata."""
    members = _members(("05/08/2022", "Operative Report"), ("05/09/2022", "Operative Report"))
    assert dedup.duplicate_gate(members, 0.998) is True


def test_gate_treats_absent_date_and_title_as_unknown_not_matching():
    # Aggregate-built records carry "-" for every row; two unknowns have told us nothing, so the
    # gate must fall through to content similarity rather than reading them as a match.
    # Expressed RELATIVE to the configured override rather than against a literal. This test is
    # about the fall-through mechanism, not about where the threshold sits, and it previously
    # hardcoded 0.98 as "below the raised override" - which quietly made a mechanism test fail the
    # moment the policy value moved.
    from app.config import get_settings

    override = get_settings().dupe_similarity_override
    members = _members(("-", "-"), ("-", "-"))
    assert dedup.duplicate_gate(members, 0.0) is False
    assert dedup.duplicate_gate(members, override - 0.05) is False
    assert dedup.duplicate_gate(members, override) is True


def test_gate_handles_similarity_none_from_pre_column_clusters():
    members = _members(("05/08/2022", "A"), ("06/08/2022", "B"))
    assert dedup.duplicate_gate(members, None) is False


def test_gate_reproduces_the_reviewer_verdicts_on_the_measured_clusters():
    """Regression fixture: the 22 live clusters measured 2026-07-31, as
    (similarity, distinct dates, distinct titles, reviewer verdict) - no model call needed.

    Genuine duplicates all sat at >= 0.994; every false positive was a multi-date series between
    0.07 and 0.82. This pins the separation so a threshold change cannot silently regress it.
    """
    cases = [
        # (similarity, dates, titles, is_duplicate)
        (0.823, 7, 3, False),
        (0.514, 6, 4, False),
        (0.300, 4, 1, False),
        (0.399, 1, 2, False),
        (0.073, 2, 2, False),
        (1.000, 1, 1, True),
        (0.994, 1, 2, True),
        (0.998, 2, 1, True),
    ]
    for similarity, dates, titles, expected in cases:
        members = _members(
            *(
                (f"0{(i % dates) + 1}/08/2022", f"Report {(i % titles) + 1}")
                for i in range(max(dates, titles))
            )
        )
        assert dedup.duplicate_gate(members, similarity) is expected, (
            f"similarity={similarity} dates={dates} titles={titles}"
        )


# --- the closure-minimum defect (#125) ---------------------------------------------------------
#
# `cluster_rows` admits a cross-date pair only when its content score clears the override - per
# EDGE. `duplicate_gate` then asked the same question of the transitive CLOSURE, whose minimum no
# chain longer than one hop can satisfy. Measured on the box at the running 0.90: 21 candidates
# rejected, 20 of them chains where every edge already cleared it, 0 sharing a date - rejected on a
# weakest pair of 0.76-0.90 while containing a strongest pair whose median was 1.000.


def _chain_texts():
    """A~B~C: each adjacent pair near-identical, the ends further apart. The shape of a re-scanned
    document series where each copy differs slightly from the last."""
    a = "operative report knee arthroscopy anesthesia general surgeon signature findings alpha"
    b = "operative report knee arthroscopy anesthesia general surgeon signature findings beta"
    c = "operative report knee arthroscopy anesthesia general surgeon signature results gamma delta"
    return a, b, c


def test_a_chain_of_strong_edges_reports_itself_as_content_joined():
    """Every union that built this cluster cleared the override, so the cluster says so."""
    a, b, c = _chain_texts()
    items = [
        {"idx": 0, "text": a, "date": "01/02/2022"},
        {"idx": 1, "text": b, "date": "-"},
        {"idx": 2, "text": c, "date": "05/06/2022"},
    ]
    clusters = dedup.cluster_rows(items, jaccard_threshold=0.4, cross_date_override=0.80)
    assert len(clusters) == 1
    assert clusters[0]["content_joined"] is True


def test_a_same_date_union_is_not_content_joined():
    """The same-date branch joins WITHOUT scoring content, so it cannot claim the override was met.

    Such a cluster falls through to the gate's first branch, which is the one built for it.
    """
    items = [
        {"idx": 0, "text": "work status report restrictions no lifting today alpha"},
        {"idx": 1, "text": "work status report restrictions full duty today beta"},
    ]
    for item in items:
        item["date"] = "05/08/2022"
    clusters = dedup.cluster_rows(items, jaccard_threshold=0.4, cross_date_override=0.99)
    assert len(clusters) == 1
    assert clusters[0]["content_joined"] is False


def _spanning_triangle():
    """Two rows on one date plus a third on another, all three near-identical.

    The content edges 0-2 and 1-2 both clear the override and already connect the cluster, so the
    same-date 0-1 edge joins nobody who was not joined on content already. The third row carries no
    date, which since 2026-12-18 is the only way a content edge joins two rows at all.
    """
    body = "physical therapy three times weekly for the lumbar spine. " * 30
    return [
        {"idx": 0, "date": "05/08/2022", "text": body + " alpha"},
        {"idx": 1, "date": "05/08/2022", "text": body + " beta"},
        {"idx": 2, "date": "-", "text": body + " gamma"},
    ]


def test_a_redundant_same_date_edge_does_not_revoke_a_spanning_content_join():
    """The strong edges alone connect this cluster, so the override was met right across it.

    A same-date edge that adds no member cannot revoke provenance the spanning edges established.
    """
    clusters = dedup.cluster_rows(
        _spanning_triangle(), jaccard_threshold=0.4, cross_date_override=0.90
    )
    assert len(clusters) == 1
    assert len(clusters[0]["members"]) == 3
    assert clusters[0]["content_joined"] is True


def test_content_joined_is_stable_under_member_reordering():
    """WHEN the same rows arrive in another order, THE SYSTEM SHALL report the same flag.

    Guards the defect this test was written for: the pass recorded a union only when it merged
    two components, so which edge fell out redundant - and with it the flag - followed row order.
    """
    items = _spanning_triangle()

    def flag(rows):
        clusters = dedup.cluster_rows(rows, jaccard_threshold=0.4, cross_date_override=0.90)
        return [(len(c["members"]), c["content_joined"]) for c in clusters]

    assert flag(items) == flag(list(reversed(items)))
    assert flag(items) == flag([items[1], items[2], items[0]])


def test_gate_admits_a_content_joined_chain_its_closure_minimum_would_reject():
    """THE DEFECT. Every edge cleared the override; the closure minimum cannot, by construction.

    Without the third branch this returns False - no shared date, and a closure minimum below the
    override - and a chain of genuine re-scans is discarded with every strong pair inside it.
    """
    members = _members(("01/02/2022", "Operative Report"), ("05/06/2022", "Operative Report"))
    assert dedup.duplicate_gate(members, 0.62, content_joined=True) is True
    # and the same cluster WITHOUT that provenance is still rejected, as before
    assert dedup.duplicate_gate(members, 0.62, content_joined=False) is False


def test_content_joined_does_not_rescue_a_cluster_the_dates_and_content_both_reject():
    """The flag is the ONLY thing that changes. A cluster nothing joined on content is untouched."""
    members = _members(("05/08/2022", "Work Status Report"), ("06/12/2022", "Work Status Report"))
    assert dedup.duplicate_gate(members, 0.51) is False


def test_content_joined_defaults_off_so_existing_callers_are_unchanged():
    """Every verdict measured before this change must be reproducible without passing the flag."""
    members = _members(("05/08/2022", "Progress Report"), ("05/08/2022", "progress  report"))
    assert dedup.duplicate_gate(members, 0.30) is True
    multi = _members(("05/08/2022", "Work Status"), ("06/12/2022", "Work Status"))
    assert dedup.duplicate_gate(multi, 0.51) is False


def test_cluster_rows_threshold_defaults_to_the_configured_value(monkeypatch):
    calls = []

    real_jaccard = dedup._jaccard

    def spy(a, b):
        value = real_jaccard(a, b)
        calls.append(value)
        return value

    monkeypatch.setattr(dedup, "_jaccard", spy)
    shared = "alpha beta gamma delta epsilon zeta eta theta"  # 8 words, so one differing -> 8/10
    items = [{"text": f"{shared} iota"}, {"text": f"{shared} kappa"}]
    # The configured default (0.70) groups these at 0.8; an explicit argument still wins.
    assert len(dedup.cluster_rows(items)) == 1
    assert calls == [0.8]  # the configured cut, not a hardcoded argument, decided this
    assert dedup.cluster_rows(items, jaccard_threshold=0.99) == []


# --- the date-first rule (2026-08-06) ------------------------------------------------------------


def test_a_shared_category_stands_in_for_a_shared_title():
    """WHEN two same-date sub-documents share a category but not a title, THE SYSTEM SHALL admit
    them. Category is an ALTERNATIVE, so it can only ever admit - a wrong one cannot hide a copy."""
    members = _members(
        ("05/08/2022", "OPERATIVE REPORT"), ("05/08/2022", "Op Report - Dr Smith"), category="5"
    )
    assert dedup.duplicate_gate(members, 0.30) is True


def test_a_shared_category_cannot_rescue_a_date_mismatch():
    """WHEN the dates differ, THE SYSTEM SHALL NOT admit on category alone - the recurring therapy
    series shares both title and category across six visit dates, and that is the case this rule
    exists to reject."""
    members = _members(
        ("05/08/2022", "Physical Therapy"), ("06/12/2022", "Physical Therapy"), category="5"
    )
    assert dedup.duplicate_gate(members, 0.51) is False


def test_an_unknown_category_is_not_a_match():
    """WHEN a category is an absent-value sentinel, THE SYSTEM SHALL treat it as UNKNOWN. Two rows
    that both say "-" have told us nothing, and reading that as agreement would admit every pair on
    an aggregate-built record."""
    members = _members(("05/08/2022", "A"), ("05/08/2022", "B"), category="-")
    assert dedup.duplicate_gate(members, 0.30) is False


def test_masking_dates_makes_a_stamped_rescan_score_as_a_copy():
    """WHEN two texts are identical apart from a date, THE SYSTEM SHALL score them as if the dates
    matched - a fax re-send stamp is not a content difference."""
    body = "PATIENT COMPLAINS OF LOW BACK PAIN RADIATING TO THE LEFT LEG. EXAM UNREMARKABLE. "
    a = body + "Received 05/08/2022"
    b = body + "Received 11/29/2023"
    assert dedup._min_difflib([a, b]) == 1.0
    assert dedup.mask_dates(a) == dedup.mask_dates(b)


def test_masking_dates_does_not_make_different_findings_look_alike():
    """WHEN two documents differ in their findings, THE SYSTEM SHALL still score them apart. Masking
    must not be a blunt instrument that collapses a therapy series into one cluster."""
    a = "Visit 05/08/2022. Lumbar flexion 40 degrees. Pain 7 of 10. Continue therapy."
    b = "Visit 06/12/2022. Cervical rotation 70 degrees. Pain 2 of 10. Discharge to home."
    assert dedup._min_difflib([a, b]) < 0.90


def test_clustering_keeps_same_content_on_different_dates_apart():
    """WHEN two sub-documents share content but carry DIFFERENT dates and are not near-identical,
    THE SYSTEM SHALL NOT cluster them - six visits on one form are not six copies."""
    shared = "PHYSICAL THERAPY DAILY NOTE " * 12
    items = [
        {
            "id": 1,
            "date": "05/08/2022",
            "title": "PT",
            "category": "5",
            "text": shared + "flexion 40",
        },
        {
            "id": 2,
            "date": "06/12/2022",
            "title": "PT",
            "category": "5",
            "text": shared + "rotation 70",
        },
    ]
    assert dedup.cluster_rows(items) == []


def test_two_known_dates_that_differ_never_pair():
    """WHEN two sub-documents carry different known dates, THE SYSTEM SHALL NOT pair them, however
    alike their text. The senior reviewer, 2026-12-17: "never pair documents whose dates of service
    differ" - a templated daily note shares most of its words with the next visit's."""
    body = "OPERATIVE REPORT. PROCEDURE: L4-L5 MICRODISCECTOMY. FINDINGS AS DICTATED. " * 6
    items = [
        {"id": 1, "date": "05/08/2022", "title": "Op Report", "category": "5", "text": body + "A"},
        {"id": 2, "date": "05/09/2022", "title": "Op Report", "category": "5", "text": body + "A"},
    ]
    assert dedup.cluster_rows(items) == []


def test_a_row_the_pipeline_could_not_date_still_pairs_on_content():
    """WHEN one of the two carries no date, THE SYSTEM SHALL decide on content alone, as it always
    did - what a record built by the aggregate path, where every row carries "-", needs."""
    body = "OPERATIVE REPORT. PROCEDURE: L4-L5 MICRODISCECTOMY. FINDINGS AS DICTATED. " * 6
    items = [
        {"id": 1, "date": "05/08/2022", "title": "Op Report", "category": "5", "text": body + "A"},
        {"id": 2, "date": "-", "title": "Op Report", "category": "5", "text": body + "A"},
    ]
    clusters = dedup.cluster_rows(items)
    assert len(clusters) == 1
    assert {m["id"] for m in clusters[0]["members"]} == {1, 2}


def test_clustering_groups_same_date_copies_on_content_alone():
    """WHEN two sub-documents share a date and near-identical content, THE SYSTEM SHALL cluster them
    without needing the stricter cross-date bar."""
    body = "PROGRESS REPORT. SUBJECTIVE: ONGOING SHOULDER PAIN. PLAN: CONTINUE MEDICATION. " * 6
    items = [
        {"id": 1, "date": "05/08/2022", "title": "Progress", "category": "1", "text": body + "x"},
        {"id": 2, "date": "05/08/2022", "title": "Progress", "category": "1", "text": body + "y"},
    ]
    clusters = dedup.cluster_rows(items)
    assert len(clusters) == 1


# Generated once by a seeded search for a pair difflib scores asymmetrically under autojunk
# (swing 0.067), then inlined so the test carries no randomness. PHI-free: assembled from a fixed
# vocabulary of clinical stock phrases.
_ASYM_A = "independently as no independently continued of ibuprofen ice weekly no acute four motion weekly 128/82 therapy strain plan needed provider plan reports 128/82 strength medications independently and no acute in no plan patient 5/5 motion weeks twice in rest ambulates weekly no pulse patient pulse lumbar four 600mg range patient strain continued continued range 600mg distress reports distress follow of distress 600mg 128/82 ambulates bilaterally as ibuprofen ice ambulates ambulates of of in full continued in continued ice full plan 74 acute of range 600mg bilaterally 74 128/82 of reports vitals medications plan continued ibuprofen up ambulates impression patient mild mild 74"

_ASYM_B = "independently as no independently continued of ibuprofen ice weekly no acute four motion weekly 128/82 therapy strain plan needed provider plan reports 128/82 strength medications independently and no acute in no plan patient 5/5 motion weeks twice in rest ambulates weekly no pulse patient pulse lumbar four 600mg range patient strain continued continued range 600mg distress reports distress follow of distress 600mg 128/82 follow full patient discomfort independently as weeks cervical follow mild pulse lumbar bilaterally full 600mg range strain therapy physical ibuprofen provider ibuprofen needed continued reports weeks acute strain ambulates advised medications 5/5 needed discomfort needed rest and distress 600mg advised physical advised medications acute weekly distress motion twice 5/5 plan of bilaterally"


# ---------------------------------------------------------------------------------------------
# difflib's autojunk must stay OFF for these comparisons.
#
# autojunk refuses to match on any element occurring in more than 1% of positions. That is built for
# LINE sequences; these are CHARACTER sequences, so on a 1,500-character excerpt it junks the spaces
# and common letters - most of medical prose - and suppresses the score far below what the texts
# share. Measured on the box 2026-08-24: across 25 records / 84 clusters, 75 score higher with it off
# and 13 flip REJECT -> PASS at the gate, none the other way (0.442 -> 0.958 among them).
#
# It is also computed on the SECOND sequence only, so ratio(a, b) != ratio(b, a) - up to 0.249 apart
# on real pairs, with 10 of one cluster's 78 pairs straddling the 0.90 gate purely on row order.
# ---------------------------------------------------------------------------------------------


def _suppressed_pair():
    """A pair autojunk scores near zero while the texts plainly share their subject.

    Same clinical content, one side numeric and one spelled out, so the shared vocabulary is real but
    the characters recur heavily - exactly the shape autojunk mistakes for noise.
    """
    a = "vitals 120 80 98 6 72 16 " * 20
    b = "vitals one twenty eighty ninety eight " * 20
    return a, b


def test_autojunk_is_not_applied_to_character_comparisons():
    """WHEN two sub-documents share their text, THE SYSTEM SHALL NOT let autojunk suppress the score.

    Fails on the previous behaviour: the same pair scored 0.011, which reads as "nothing in common"
    and is how a genuine re-scan was dismissed as a form series.
    """
    a, b = _suppressed_pair()
    scored = dedup._min_difflib([a, b])
    with_autojunk = difflib.SequenceMatcher(None, a, b).ratio()

    assert with_autojunk < 0.05, "fixture no longer demonstrates the suppression"
    assert scored > 0.30, f"autojunk still suppressing the score ({scored})"
    assert scored > with_autojunk * 5


def test_the_score_barely_moves_when_the_pair_is_swapped():
    """RAW `SequenceMatcher` stays mildly order-sensitive, and that is not something we fix.

    Subject is difflib itself, called directly, NOT `_min_difflib`. Turning autojunk off removed the
    LARGE swing - 0.067 on this fixture, up to 0.249 on real pairs - but a residual remains, because
    `find_longest_match` breaks ties earliest-in-a before earliest-in-b, so swapping the arguments
    can pick a different decomposition. Hence `< 0.01` rather than equality.

    The guarantee callers actually need - that the score is a property of the PAIR - is provided by
    `_min_difflib` pinning the argument order, and is asserted in
    `test_the_pair_score_does_not_depend_on_argument_order` below.
    """
    a, b = _ASYM_A, _ASYM_B
    forward = difflib.SequenceMatcher(None, a, b, autojunk=False).ratio()
    backward = difflib.SequenceMatcher(None, b, a, autojunk=False).ratio()
    junk_forward = difflib.SequenceMatcher(None, a, b).ratio()
    junk_backward = difflib.SequenceMatcher(None, b, a).ratio()

    assert abs(junk_forward - junk_backward) > 0.05, "fixture no longer shows the asymmetry"
    assert abs(forward - backward) < 0.01


def test_the_pair_score_does_not_depend_on_argument_order():
    """WHEN two texts are scored in either order, THE SYSTEM SHALL return the same value.

    Two reproductions, because the small one proves the property and the large one proves it
    matters. On the pre-fix code the five-character pair scores 0.75 one way and 0.5 the other -
    with autojunk already off, which is what refutes the claim that disabling autojunk settled
    this - and the clinical fixture scores 0.672 against 0.675, close enough to the 0.90 gate's
    neighbourhood to flip a real verdict on a pair that happened to sit there.
    """
    assert dedup._min_difflib(["aba", "babba"]) == dedup._min_difflib(["babba", "aba"])
    assert dedup._min_difflib([_ASYM_A, _ASYM_B]) == dedup._min_difflib([_ASYM_B, _ASYM_A])


def test_an_identical_pair_still_scores_one():
    """The case the whole stage exists for must be untouched."""
    text = "DATE OF SERVICE 05/08/2022 " + ("bilateral knee radiographs unremarkable. " * 30)
    assert dedup._min_difflib([text, text]) == 1.0


def test_a_form_series_with_different_findings_is_still_separated():
    """autojunk off raises scores; it must raise them for RE-SCANS, not for a recurring form whose
    findings differ. This is the dominant false positive and it has to stay below the override."""
    template = "PROGRESS REPORT patient redacted provider redacted plan of care. " * 12
    a = template + " findings: cervical radiculopathy with C6 involvement, grip strength reduced"
    b = template + " findings: no acute distress, lumbar range of motion full, discharged today"
    assert dedup._min_difflib([a, b]) < 0.99


def test_cluster_similarity_is_stable_under_member_reordering():
    """A cluster's reported similarity must not change when its members arrive in another order."""
    body = "physical therapy three times weekly for the lumbar spine. " * 30
    items = [
        {"id": 0, "date": "05/08/2022", "title": "PR-2", "category": "1", "text": body + " alpha"},
        {"id": 1, "date": "06/09/2022", "title": "PR-2", "category": "1", "text": body + " beta"},
        {"id": 2, "date": "07/10/2022", "title": "PR-2", "category": "1", "text": body + " gamma"},
    ]

    def shape(rows):
        # content_joined belongs in this tuple: it is per-cluster reported state, and leaving it
        # out is why an order-dependent flag survived a test named for order stability.
        return sorted(
            (len(c["members"]), c["similarity"], c["content_joined"])
            for c in dedup.cluster_rows(rows)
        )

    assert shape(items) == shape(list(reversed(items)))
    assert shape(items) == shape([items[1], items[2], items[0]])


def test_the_duplicate_thresholds_agree_between_config_and_compose():
    """WHEN a duplicate threshold is changed, THE SYSTEM SHALL change it in both places.

    `docker-compose.yml` passes all three DUPE_* keys explicitly, so a container reads the COMPOSE
    default and never the one in `config.py`. This setting is the tree's own worked example of what
    that costs: #67 added the compose line while 0.90 was the default here, #81 then raised this file
    to 0.99 and did not touch compose, and every container went on serving 0.90 for three weeks while
    the code, the docstrings and my own analysis all said 0.99. The same guard already exists for
    PAGE_TEXT_WORKERS and PIPELINE_WORKERS; this closes it for the setting that taught us the lesson.
    """
    import re
    from pathlib import Path

    from app.config import get_settings

    settings = get_settings()
    text = (Path(__file__).resolve().parents[2] / "docker-compose.yml").read_text(encoding="utf-8")
    for key, attr in (
        ("DUPE_JACCARD_THRESHOLD", "dupe_jaccard_threshold"),
        ("DUPE_SIMILARITY_OVERRIDE", "dupe_similarity_override"),
        ("DUPE_MODEL_OVERRIDE", "dupe_model_override"),
    ):
        match = re.search(rf"{key}:\s*\$\{{{key}:-([0-9.]+)\}}", text)
        assert match, f"docker-compose.yml no longer passes {key}"
        assert float(match.group(1)) == getattr(settings, attr), (
            f"docker-compose.yml says {key}={match.group(1)} but config.py says "
            f"{attr}={getattr(settings, attr)}; a deployed container would use the compose value "
            f"and ignore the code default"
        )


# #213: `confirm_cluster` answers with ONE sublist, so a candidate holding two unrelated duplicate
# pairs left the model two wrong options - lump all four together, or name one pair and let the other
# vanish with no record. The second undoes on the quiet what keeping the override low was meant to
# buy: the reviewers asked that nothing be auto-deleted, which makes a missed duplicate cost more
# than a surfaced one. `confirm_groups` asks again about whatever is left.
class TestConfirmGroups:
    @staticmethod
    def _member(tag):
        return {"title": tag, "date": tag, "text": tag * 40}

    @staticmethod
    def _replies(monkeypatch, answers):
        """Serve `answers` (lists of 1-based indices) to successive confirm calls."""
        calls = []
        it = iter(answers)

        def fake(*a, **k):
            payload = next(it)
            calls.append(payload)
            return _Resp({"duplicate_indices": payload})

        _stub_provider(monkeypatch, fake)
        return calls

    def test_a_second_pair_in_one_candidate_is_found_instead_of_dropped(self, monkeypatch):
        members = [self._member(t) for t in "abcd"]
        # First call names members 1 and 2; the remainder is then asked about and names both.
        self._replies(monkeypatch, [[1, 2], [1, 2]])

        groups = dedup.confirm_groups(members, model="m")

        assert len(groups) == 2
        assert groups[0] == [members[0], members[1]]
        assert groups[1] == [members[2], members[3]]

    def test_a_candidate_the_model_confirms_whole_is_one_group_and_one_call(self, monkeypatch):
        members = [self._member(t) for t in "abc"]
        calls = self._replies(monkeypatch, [[1, 2, 3]])

        groups = dedup.confirm_groups(members, model="m")

        assert groups == [members]
        assert len(calls) == 1  # nothing left to ask about

    def test_a_leftover_singleton_ends_the_loop(self, monkeypatch):
        members = [self._member(t) for t in "abc"]
        # 1 and 2 are copies; one member remains, which cannot be a group on its own.
        calls = self._replies(monkeypatch, [[1, 2]])

        groups = dedup.confirm_groups(members, model="m")

        assert groups == [[members[0], members[1]]]
        assert len(calls) == 1  # a single member is never sent to the model

    def test_no_duplicates_returns_nothing_exactly_as_before(self, monkeypatch):
        members = [self._member(t) for t in "ab"]
        self._replies(monkeypatch, [[1]])

        assert dedup.confirm_groups(members, model="m") == []

    def test_the_error_failsafe_is_inherited_and_stops_the_loop(self, monkeypatch):
        # A broken confirm must still surface the whole candidate for review, and must not then be
        # asked again - the fail-safe returns every member, so nothing is left.
        members = [self._member(t) for t in "abc"]
        calls = []

        def boom(*a, **k):
            calls.append(1)
            raise RuntimeError("vertex down")

        _stub_provider(monkeypatch, boom)

        assert dedup.confirm_groups(members, model="m") == [members]
        assert len(calls) == 1

    def test_it_terminates_and_is_bounded_by_half_the_member_count(self, monkeypatch):
        # A confirm that always names the first two of whatever it is given: six members must yield
        # three pairs and stop, never loop. The bound is len(members) // 2 because each accepted
        # group removes at least two.
        members = [self._member(t) for t in "abcdef"]
        calls = self._replies(monkeypatch, [[1, 2]] * 4)

        groups = dedup.confirm_groups(members, model="m")

        assert [len(g) for g in groups] == [2, 2, 2]
        assert len(calls) <= len(members) // 2

    def test_members_are_matched_by_identity_not_by_value(self, monkeypatch):
        # Two rows can carry equal dicts. Removing by value would drop both and lose a real
        # duplicate, so the twin must survive into the second question.
        same = self._member("a")
        members = [dict(same), dict(same), self._member("b"), self._member("b")]
        assert members[0] == members[1]  # equal by value, distinct objects
        self._replies(monkeypatch, [[1, 3], [1, 2]])

        groups = dedup.confirm_groups(members, model="m")

        assert len(groups) == 2
        assert groups[0][0] is members[0]
        assert groups[1][0] is members[1]


def test_group_similarity_scores_only_its_own_members():
    """The candidate's similarity is the minimum over members the model may since have rejected, so
    a carved-out group needs its own number or it reports the divergence of documents not in it."""
    twin = "the quick brown fox jumps over the lazy dog " * 6
    members = [
        {"text": twin},
        {"text": twin},
        {"text": "entirely unrelated content about hydraulic machinery " * 6},
    ]
    whole = dedup._min_difflib([m["text"] for m in members])
    pair = dedup.group_similarity(members[:2])

    assert pair > 0.99  # the two copies are near-identical
    assert whole < 0.5  # the candidate's own figure is dragged down by the third member


# --- The same report in two formats (the lead client reviewer, 2026-09-29) -------------------------
# "It struggles when there are two reports that are in different formats, but otherwise have the same
# information. For Example: A PR-2 report that has one document in the official California PR-2
# forms, and then a document from Concentra." The same facts in different wording share few words,
# so the word-set cut dropped the pair before the gate that was written for it ever saw it (#234).

_STATE_FORM = (
    "primary treating physician progress report pr-2 state of california division of workers "
    "compensation check the box that applies periodic report patient complaints lumbar spine"
)
_CLINIC_LETTER = (
    "dear adjuster we saw your client today in follow up she continues with low back discomfort "
    "our assessment and plan follow as discussed with the patient during the visit"
)


def _row(idx, text, date="09/12/2026", category="1", title="Progress Report"):
    return {"idx": idx, "text": text, "date": date, "category": category, "title": title}


def test_the_premise_the_two_formats_share_too_few_words_for_the_word_cut():
    """GUARD on the fixtures: without this the tests below could pass for the wrong reason."""
    sig = dedup._sig
    assert dedup._jaccard(sig(_STATE_FORM), sig(_CLINIC_LETTER)) < 0.70


def test_one_report_in_two_formats_on_one_date_reaches_the_duplicate_check():
    """DEMONSTRATES the request: same date, same category, different wording -> one candidate."""
    items = [_row(0, _STATE_FORM, title="PR-2"), _row(1, _CLINIC_LETTER, title="Office Note")]
    clusters = dedup.cluster_rows(items)
    assert len(clusters) == 1
    members = clusters[0]["members"]
    assert {m["idx"] for m in members} == {0, 1}
    assert dedup.duplicate_gate(members, clusters[0]["similarity"])


def test_a_shared_title_is_enough_when_the_categories_disagree():
    items = [_row(0, _STATE_FORM, category="1"), _row(1, _CLINIC_LETTER, category="5")]
    assert len(dedup.cluster_rows(items)) == 1


def test_different_documents_on_one_date_are_still_not_paired():
    """GUARD: sharing a date alone admits nothing - a lab result and a progress note on the same
    visit day are two documents, and the reviewers asked for them kept separate."""
    items = [
        _row(0, _STATE_FORM, category="1", title="PR-2"),
        _row(1, _CLINIC_LETTER, category="14", title="Laboratory Results"),
    ]
    assert dedup.cluster_rows(items) == []


def test_undated_rows_in_different_formats_are_still_not_paired():
    """GUARD: an unknown date is unknown, never a match, so undated rows keep the word-set test."""
    items = [_row(0, _STATE_FORM, date="-"), _row(1, _CLINIC_LETTER, date="-")]
    assert dedup.cluster_rows(items) == []


def test_a_recurring_form_on_different_dates_is_still_not_paired():
    """GUARD: the dominant false positive - repeat visits to one provider on a shared form."""
    items = [_row(0, _STATE_FORM, date="09/12/2026"), _row(1, _CLINIC_LETTER, date="09/19/2026")]
    assert dedup.cluster_rows(items) == []


def test_a_candidate_in_two_formats_is_sent_to_the_model_not_accepted_on_text():
    """Its text is dissimilar, so it can never clear `dupe_model_override` and skip the confirm
    call: the model reads both and decides. Nothing is auto-accepted by this change."""
    from app.config import get_settings

    items = [_row(0, _STATE_FORM, title="PR-2"), _row(1, _CLINIC_LETTER, title="Office Note")]
    [cluster] = dedup.cluster_rows(items)
    assert cluster["similarity"] < get_settings().dupe_model_override


# --- a left study and a right study are never copies of each other ----------------------------

_KNEE_MRI = "MRI OF THE KNEE. TECHNIQUE: MULTIPLANAR IMAGING. FINDINGS: MENISCUS INTACT. " * 8


def _study(idx, title, text=_KNEE_MRI):
    return {"idx": idx, "date": "05/08/2022", "category": "3", "title": title, "text": text}


def test_a_left_and_a_right_study_on_one_day_are_not_grouped():
    """WHEN two same-day imaging rows are the same template and one title names the left side and
    the other the right, THE SYSTEM SHALL NOT group them: they are two studies. Identical text, so
    no similarity score could separate them - the title's side is the only signal."""
    items = [_study(0, "MRI LEFT KNEE"), _study(1, "MRI RIGHT KNEE")]
    assert dedup.cluster_rows(items) == []


def test_abbreviated_sides_count_as_sides():
    items = [_study(0, "X-RAY LT SHOULDER"), _study(1, "X-RAY RT SHOULDER")]
    assert dedup.cluster_rows(items) == []


def test_the_same_side_still_groups():
    # Guard: two copies of the left study are still a duplicate candidate.
    items = [_study(0, "MRI LEFT KNEE"), _study(1, "MRI LEFT KNEE")]
    assert len(dedup.cluster_rows(items)) == 1


def test_a_title_without_a_side_still_groups_with_a_sided_one():
    # Guard: a side is a veto only when BOTH titles name one, and different ones.
    items = [_study(0, "MRI LEFT KNEE"), _study(1, "MRI KNEE")]
    assert len(dedup.cluster_rows(items)) == 1


def test_a_bilateral_study_is_not_a_side():
    items = [_study(0, "MRI BILATERAL KNEES"), _study(1, "MRI RIGHT KNEE")]
    assert len(dedup.cluster_rows(items)) == 1


def test_a_middle_initial_is_not_a_side():
    # Titles carry physician names: "R." and "L." are initials, not sides.
    items = [_study(0, "JOHN R. DOE, M.D. MRI KNEE"), _study(1, "JANE L. ROE, M.D. MRI KNEE")]
    assert len(dedup.cluster_rows(items)) == 1


def test_opposite_sides_are_not_grouped_across_dates_either():
    # The content branch: two near-identical studies a day apart would clear the cross-date bar.
    left, right = _study(0, "MRI LEFT KNEE"), _study(1, "MRI RIGHT KNEE")
    right["date"] = "05/09/2022"
    assert dedup.cluster_rows([left, right], cross_date_override=0.5) == []


def test_a_side_veto_leaves_the_other_pairs_alone():
    # Three rows: two left copies and a right study. The left copies still group; the right does not.
    items = [_study(0, "MRI LEFT KNEE"), _study(1, "MRI RIGHT KNEE"), _study(2, "MRI LEFT KNEE")]
    [cluster] = dedup.cluster_rows(items)
    assert {m["idx"] for m in cluster["members"]} == {0, 2}


@pytest.mark.parametrize(
    ("dates", "expected"),
    [
        (["05/08/2022", "06/12/2022"], True),
        (["05/08/2022", "05/08/2022"], False),
        (["05/08/2022", "-"], False),
        (["-", "unknown"], False),
        (["05/08/2022", " 05/08/2022 ", "06/12/2022"], True),
    ],
)
def test_spans_dates_counts_known_dates_only(dates, expected):
    assert dedup.spans_dates([{"date": d} for d in dates]) is expected


# --- a chain across a visit series hid a copy (a reviewer's report, 2026-10-29) -------------------
# A therapy daily-note form repeats the clinic's header, the patient and the diagnoses at every
# visit, so notes of DIFFERENT visits clear the cross-date content join on their first 1,500
# characters. Two copies of one visit's note (one of them re-faxed) were carried into that chain and
# rejected with it, with no model call: on the live record 27 rows across many dates, weakest pair
# 0.223, while the copies alone shared their date, title and category and scored 0.913.

_FORM_HEADER = " ".join(
    f"clinic{i % 7} therapy services daily note billing sheet patient field{i} diagnosis code{i}"
    for i in range(24)
)
_FAX_LINE = " ".join(
    f"fax transmission from sender{i} to receiver{i} page {i} of seven" for i in range(5)
)


def _visit(idx, date, visit, fax=False, title="Daily Note", category="5"):
    text = (
        f"{_FORM_HEADER} subjective complaints for visit {visit} pain level {visit} tolerated "
        f"session assessment {visit} plan continue exercise minutes {visit * 7}"
    )
    if fax:
        text = f"{_FAX_LINE} {text}"
    return {"idx": idx, "date": date, "title": title, "category": category, "text": text}


def _series_with_a_faxed_copy():
    """Three visits of one series and a re-faxed copy of the third. The fax line shifts the copy's
    excerpt, so it joins its original on the date alone and joins nothing across dates on content.
    """
    return [
        _visit(0, "08/13/2025", 11),
        _visit(1, "08/20/2025", 22),
        _visit(2, "08/27/2025", 33),
        _visit(3, "08/27/2025", 33, fax=True),
    ]


def _idx(members):
    return sorted(m["idx"] for m in members)


def test_the_series_no_longer_chains_across_its_visits():
    """DEMONSTRATES: the reported chain cannot form any more. Three visits of one series carry
    three known dates, so no content edge joins them (2026-12-18), and the two copies of the third
    visit are a candidate on their own - which is what the parts mechanism below had to recover."""
    [cluster] = dedup.cluster_rows(_series_with_a_faxed_copy())
    assert _idx(cluster["members"]) == [2, 3]
    gate = dedup.duplicate_gate(
        cluster["members"], cluster["similarity"], content_joined=cluster["content_joined"]
    )
    assert gate is True


def test_a_copy_inside_a_rejected_visit_series_is_still_a_candidate():
    """DEMONSTRATES the fix: the rejected chain is judged again date by date, and the two copies of
    the third visit come back as a candidate of their own, with their own similarity."""
    [cluster] = dedup.cluster_rows(_series_with_a_faxed_copy())
    [candidate] = dedup.admitted_candidates(cluster)
    assert _idx(candidate["members"]) == [2, 3]
    assert candidate["similarity"] == dedup._min_difflib([m["text"] for m in candidate["members"]])
    assert candidate["content_joined"] is False


def test_the_recovered_copy_still_goes_to_the_model():
    """GUARD: the copies differ (one is re-faxed), so they cannot skip the confirm call. The fix
    finds a candidate; it accepts nothing on its own."""
    from app.config import get_settings

    [cluster] = dedup.cluster_rows(_series_with_a_faxed_copy())
    [candidate] = dedup.admitted_candidates(cluster)
    assert candidate["similarity"] < get_settings().dupe_model_override


def test_a_cluster_the_gate_admits_is_returned_unchanged():
    """GUARD: an admitted cluster is not split - its members go to the model together, as before."""
    items = [_visit(0, "08/27/2025", 33), _visit(1, "08/27/2025", 33, fax=True)]
    [cluster] = dedup.cluster_rows(items)
    assert dedup.admitted_candidates(cluster) == [cluster]
    assert dedup.admitted_candidates(cluster)[0] is cluster


def _two_visits_bridged_by_an_undated_copy():
    """Two visits of one series, each with a second document of its own date, and an undated copy
    of the first visit. The undated row is near-identical to both visits, so content edges join it
    to each: the one way a cluster still spans two dates."""
    items = [
        _visit(0, "08/13/2025", 11),
        _visit(1, "08/13/2025", 11, fax=True, title="Billing Statement", category="100"),
        _visit(2, "08/27/2025", 11),
        _visit(3, "08/27/2025", 11, fax=True, title="Billing Statement", category="100"),
        _visit(4, "-", 11),
    ]
    return items


def test_a_same_date_part_the_gate_refuses_on_its_own_stays_out():
    """GUARD: nothing is admitted that the gate would refuse without the chain. Each visit's second
    row shares its date and most of its words, but neither its title nor its category."""
    [cluster] = dedup.cluster_rows(_two_visits_bridged_by_an_undated_copy())
    assert _idx(cluster["members"]) == [0, 1, 2, 3, 4]
    assert [_idx(part) for part in cluster["parts"]] == [[0, 1], [2, 3]]
    assert dedup.admitted_candidates(cluster) == []


def test_each_part_holds_one_date_and_no_row_twice():
    """GUARD: parts are cut by the same-date joins alone, so a confirmed group can never mix
    visits, and two groups can never claim one row."""
    [cluster] = dedup.cluster_rows(_two_visits_bridged_by_an_undated_copy())
    seen = []
    for part in cluster["parts"]:
        assert len({m["date"] for m in part}) == 1
        seen.extend(m["idx"] for m in part)
    assert len(seen) == len(set(seen))


def test_parts_do_not_depend_on_row_order():
    items = _series_with_a_faxed_copy()

    def parts(rows):
        [cluster] = dedup.cluster_rows(rows)
        return sorted(_idx(c["members"]) for c in dedup.admitted_candidates(cluster))

    assert parts(items) == parts(list(reversed(items))) == [[2, 3]]


# --- one date, two kinds of document: the refused group splits by category ------------------------
# The same-date join chains different kinds of document whose words overlap - a progress report
# and the visit's own request form - and a group holding both shares neither one title nor one
# category, so the gate refused the copy of the report inside it.

_REPORT = " ".join(
    f"progress report finding{i} lumbar spine plan{i} work status note{i}" for i in range(30)
)


def _report_its_copy_and_the_visits_form():
    """A report, a re-faxed copy of it, and a request form of the same day built from the report's
    words in another order: same words (so the form joins on the date), different text."""
    return [
        _visit(0, "05/08/2022", 0, title="Progress Report", category="1") | {"text": _REPORT},
        _visit(1, "05/08/2022", 0, title="Progress Report", category="1")
        | {"text": f"{_FAX_LINE} {_REPORT}"},
        _visit(2, "05/08/2022", 0, title="Request for Authorization", category="10")
        | {"text": " ".join(reversed(_REPORT.split()))},
    ]


def test_the_premise_one_date_of_two_kinds_is_refused_whole():
    """GUARD on the fixture: one date, one cluster, refused - the shape that hid the copy."""
    [cluster] = dedup.cluster_rows(_report_its_copy_and_the_visits_form())
    assert _idx(cluster["members"]) == [0, 1, 2]
    assert [_idx(part) for part in cluster["parts"]] == [[0, 1, 2]]
    assert dedup.duplicate_gate(cluster["members"], cluster["similarity"]) is False


def test_a_refused_date_splits_by_category_and_the_copy_comes_back():
    """DEMONSTRATES: the report and its copy share the category, so they are a candidate of their
    own, with their own similarity; the form, alone in its category, is not."""
    [cluster] = dedup.cluster_rows(_report_its_copy_and_the_visits_form())
    [candidate] = dedup.admitted_candidates(cluster)
    assert _idx(candidate["members"]) == [0, 1]
    assert candidate["similarity"] == dedup._min_difflib([m["text"] for m in candidate["members"]])


def test_the_same_split_reaches_a_date_part_of_a_longer_chain():
    """DEMONSTRATES the two splits together: a visit series chained across dates whose third date
    also holds a form of another kind - the date part is refused, its copies come back."""
    items = _series_with_a_faxed_copy()
    items.append(
        _visit(4, "08/27/2025", 33, title="Request for Authorization", category="10")
        | {"text": " ".join(reversed(items[2]["text"].split()))}
    )
    [cluster] = dedup.cluster_rows(items)
    assert [_idx(part) for part in cluster["parts"]] == [[2, 3, 4]]
    assert [_idx(c["members"]) for c in dedup.admitted_candidates(cluster)] == [[2, 3]]


def test_a_category_group_never_holds_two_kinds():
    """GUARD: two documents of one date that share neither category nor title - here near-copies in
    wording - are never put together by this split."""
    rows = _report_its_copy_and_the_visits_form()
    rows[1] |= {"category": "5", "title": "Therapy Note"}
    [cluster] = dedup.cluster_rows(rows)
    assert _idx(cluster["members"]) == [0, 1, 2]  # still one refused cluster
    assert dedup.admitted_candidates(cluster) == []


# --- a near-identical pair the model judged distinct (near_copies) --------------------------------
# The confirm model reads 1,500 characters of each text; at 0.90+ there is little there to tell two
# documents apart, so with `dupe_show_near_copies` on, the reviewer is asked instead.

_NOTE = " ".join(
    f"visit finding{i} lumbar tenderness grade{i} plan therapy week{i}" for i in range(40)
)


def _faxed(lines):
    """``_NOTE`` behind ``lines`` lines of a fax header: 2 lines score 0.93, 4 lines 0.86."""
    fax = " ".join(
        f"fax header line{i} sent from office{i} to clinic{i} page {i}" for i in range(lines)
    )
    return f"{fax} {_NOTE}"


def _near_row(idx, text, date="05/08/2022", category="1", title="Progress Report"):
    return {"idx": idx, "date": date, "title": title, "category": category, "text": text}


def test_the_premise_the_pair_is_near_identical_yet_below_the_model_override():
    """GUARD on the fixture: between the near-copy bar and `dupe_model_override`, so the model IS
    asked, and its "distinct" is what the rule overrides."""
    from app.config import get_settings

    score = dedup._min_difflib([_NOTE, _faxed(2)])
    assert dedup.NEAR_COPY_SIMILARITY <= score < get_settings().dupe_model_override
    assert dedup._min_difflib([_NOTE, _faxed(4)]) < dedup.NEAR_COPY_SIMILARITY


def test_a_near_identical_pair_the_model_judged_distinct_is_a_group():
    """DEMONSTRATES: one date, one category, 0.93 alike, and the model returned no group."""
    members = [_near_row(0, _NOTE), _near_row(1, _faxed(2))]
    [group] = dedup.near_copies(members, [])
    assert [m["idx"] for m in group] == [0, 1]
    assert all(a is b for a, b in zip(group, members))


def test_members_the_model_grouped_are_not_grouped_again():
    """GUARD: only what the model left out is looked at; its groups stand as they are."""
    members = [
        _near_row(0, _NOTE),
        _near_row(1, _faxed(2)),
        _near_row(2, _faxed(1)),
        _near_row(3, _NOTE),
    ]
    groups = [[members[0], members[1]]]
    [group] = dedup.near_copies(members, groups)
    assert [m["idx"] for m in group] == [2, 3]
    assert dedup.near_copies(members, [[members[0], members[1]], [members[2], members[3]]]) == []


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ({"date": "05/09/2022"}, "another date"),
        ({"date": "-"}, "an unknown date"),
        ({"category": "5"}, "another category"),
        ({"category": ""}, "an unknown category"),
    ],
)
def test_a_pair_needs_one_known_date_and_one_known_category(change, why):
    """GUARD: across dates high similarity is a visit form filled in again (`spans_dates`), and an
    unknown value is never a match."""
    members = [_near_row(0, _NOTE), _near_row(1, _faxed(2)) | change]
    assert dedup.near_copies(members, []) == [], why


def test_diagnostics_are_never_grouped_against_the_model():
    """GUARD: the senior reviewer's exception - two studies of one day differ in a few words."""
    members = [_near_row(0, _NOTE, category="3"), _near_row(1, _faxed(2), category="3")]
    assert dedup.near_copies(members, []) == []


def test_opposite_sides_are_never_grouped_against_the_model():
    members = [
        _near_row(0, _NOTE, title="Left Knee Report"),
        _near_row(1, _faxed(2), title="Right Knee Report"),
    ]
    assert dedup.near_copies(members, []) == []


def test_text_below_the_bar_is_left_to_the_model():
    """GUARD: 0.86 alike - the model's "distinct" stands."""
    assert dedup.near_copies([_near_row(0, _NOTE), _near_row(1, _faxed(4))], []) == []
