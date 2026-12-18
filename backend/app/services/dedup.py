"""Duplicate-document clustering for the pre-summarize Duplicates review (problem #1).

Two steps:
- `cluster_rows` groups sub-documents whose OCR text is lexically near-identical (word-set Jaccard
  union-find - the cheap/instant/free candidate finder), and attaches a char-level difflib
  `similarity` per cluster so true re-scans (high) are distinguishable from a recurring form series
  that merely shares boilerplate (low). A pair sharing a known date and a known category or title
  joins without the word-set test, so the same report in two formats reaches the confirm step.
  `admitted_candidates` applies `duplicate_gate`, and judges a rejected cluster again date by date
  so a chain across a visit series cannot take a copy down with it. Pure - no I/O.
- `confirm_cluster` asks the cheapest model to adjudicate which candidate members are copies of the
  SAME document (vs different visits sharing a template). Text-only; no page images.
"""

import difflib
import itertools
import json
import logging
import re
from collections import Counter

from app.config import get_settings
from app.services.llm import TextPart, provider_for_stage
from app.worker.failures import JobCancelled

logger = logging.getLogger(__name__)

_EXCERPT_CHARS = 1500

CONFIRM_PROMPT = (
    "You are given several scanned sub-documents from ONE medical record that share similar text. "
    "Decide which of them are copies or re-scans of the SAME underlying document (same encounter and "
    "content - even if a cover/first page differs or scan quality varies), as opposed to DIFFERENT "
    "documents that merely share a form template or boilerplate (e.g. the same visit form filled out "
    "on different dates, with different findings). Return the 1-based indices that are copies of the "
    "same document. If they are all distinct documents, return an empty list."
)

# Ordinary JSON Schema, lowercase. `gemini.py`'s `to_gemini_schema` rewrites these type names into
# google-genai's uppercase dialect, so writing one vendor's spelling here would make that vendor the
# default and every other one the special case. Shape unchanged from the uppercase version.
_CONFIRM_SCHEMA = {
    "type": "object",
    "properties": {"duplicate_indices": {"type": "array", "items": {"type": "integer"}}},
    "required": ["duplicate_indices"],
}


# Date grammar, reused from summary_doi's rather than written a third time: slash/dot/dash separated,
# 1-2 digit month and day, 2-4 digit year. Masking these out is what stops a stamped or handwritten
# date - a fax re-send line, a received stamp - from making two scans of ONE document score lower than
# they should. It cannot make a recurring therapy series look alike, because those differ in their
# findings, not merely in their dates.
# NUMERIC forms only, and MEASURED rather than assumed. Extending this to ISO (2026-09-09) and
# spelled-out ("Sep 9, 2026") dates looks obviously right - those forms appear in 785 of the 3,755
# stored excerpts on the box and go unmasked - and it is NOT justified.
#
# Masking can only matter for a CROSS-DATE pair. Two documents sharing a date carry the same token
# whether it is masked or not, so the same-date branch of `duplicate_gate` is unaffected either
# way. Measured over the cross-date population that clears the Jaccard pre-gate (16,606 pairs,
# 1,500 sampled through the real `_min_difflib`):
#
#     pairs whose score moves at all   117 of 1,500  (7.8%)
#     mean movement                    -0.0006       NEGATIVE
#     verdict flips at 0.90 / 0.99     2 / 0
#
# The mean is negative because replacing a varied date with a fixed-length placeholder shifts the
# character alignment difflib matches on, which costs about as often as it helps. So there is no
# measured case for widening it, and the obvious-looking change would rest on an intuition the
# data does not support. Re-measure before revisiting; do not reason about it from the 785.
_DATE_LIKE = re.compile(r"\b\d{1,2}[/.\-]\d{1,2}[/.\-]\d{2,4}\b")
_DATE_MASK = "DATEMASK"


def mask_dates(text):
    """``text`` with date-shaped tokens replaced by a fixed placeholder.

    Applied to BOTH the candidate finder and the similarity score, so the two always agree on what
    they are comparing. The placeholder is a word rather than an empty string, so removing a date
    cannot run its neighbours together into a token present in neither document.
    """
    return _DATE_LIKE.sub(_DATE_MASK, text or "")


def _sig(text):
    return set(re.findall(r"[a-z0-9]{2,}", mask_dates(text).lower()))


def _jaccard(a, b):
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _find(parent: list[int], x: int) -> int:
    """Union-find root of ``x`` in ``parent``, compressing the path it walks.

    Module-level rather than a closure because `cluster_rows` keeps two of these structures over
    the same rows and they must not diverge in behaviour.
    """
    while parent[x] != x:
        parent[x] = parent[parent[x]]
        x = parent[x]
    return x


def _min_difflib(texts):
    """The lowest pairwise char-level ratio across ``texts`` (1.0 for a single item). Low = the
    members diverge in content (likely a recurring-form series), high = near-identical re-scans.

    Compares only the first ``_EXCERPT_CHARS`` of each member - the same window the AI-confirm call
    reads. difflib is quadratic in length AND in member count, so full text costs minutes on a
    re-scanned transcript. Measured on a real 6-member cluster (13k chars each): 0.219 truncated vs
    0.068 full, 33ms vs 1132ms - the verdict (a form series, nowhere near a true copy's 1.000) is
    unchanged at 34x less cost.

    ``autojunk=False`` is REQUIRED here, not a preference. difflib's autojunk heuristic treats any
    element occurring in more than 1% of positions as junk and refuses to match on it. That is built
    for LINE sequences, where a line repeated throughout a file really is noise. These are CHARACTER
    sequences, so on a 1,500-character excerpt it junks every character appearing more than ~15
    times - the spaces and the common letters, which is most of medical prose. The result is a
    similarity score suppressed far below what the texts actually share.

    Measured on the box 2026-08-24 over every stored record. Across 25 records / 84 candidate
    clusters, **75 clusters score higher with autojunk off and 13 flip from REJECT to PASS at the
    gate, none the other way** - among them 0.442 -> 0.958, 0.431 -> 0.909 and 0.514 -> 0.931, which
    are near-identical re-scans the gate was dismissing as a recurring form series. Recall is the
    direction that costs content here: a missed duplicate ships two near-identical paragraphs to a
    client with nothing on screen to hint at it.

    A second symptom showed the score was not even a well-defined property of a PAIR: autojunk is
    computed on the SECOND sequence only, so ``ratio(a, b) != ratio(b, a)``. On the 78 pairs of one
    real 13-member cluster, swapping the arguments moved a score by up to **0.249** (0.894 one way,
    0.645 the other) and 10 of those pairs straddled the 0.90 gate - so whether two sub-documents
    counted as candidate copies turned on which of them held the lower ``idx``.

    THIS FILE PREVIOUSLY CLAIMED "turning autojunk off collapsed that swing to 0.000 on every pair
    measured", AND THAT WAS WRONG - true of the one cluster it was measured on, false in general.
    Autojunk was *a* cause and disabling it removed that one. A second cause is structural and
    survives it: ``find_longest_match`` returns the maximal block that "starts earliest in a, and of
    all those ... starts earliest in b" (CPython ``difflib.py``), a tie-break that ranks position in
    ``a`` above position in ``b``. Swap the arguments and a different block can win the tie, which
    changes the whole recursive decomposition and the matched total ``M``; ``ratio()`` is ``2M/T``
    and only ``T`` is symmetric. With autojunk already off, ``ratio("aba", "babba")`` is 0.750 and
    ``ratio("babba", "aba")`` is 0.500. `test_dedup.py` knew this - its swap test asserts
    ``< 0.01`` rather than equality - while this docstring said the opposite, and the contradiction
    is why nobody looked again for a month.

    Ties need repeated substrings, so it is REPETITION that decides whether this bites, and the
    13-member cluster measured had little. Across three synthetic corpora: distinct clinical prose
    0.1% of pairs asymmetric and no gate verdict affected, two scans of one form 0.0%, and a
    recurring FORM SERIES - the dominant real false positive, boilerplate-heavy and scoring
    0.869-0.982 astride the gate - **90% asymmetric with 12.75% of gate verdicts decided by row
    order alone**. Real duplicates score 0.916-1.000 and are untouched, so what row order decided
    was whether a false positive cost a confirm call, never whether a duplicate was found.

    FIXED by sorting the excerpts below, which pins the argument order. Note what that does and does
    not do: difflib remains asymmetric, and this function stops exposing it. Sorting was chosen over
    max/min/mean of both directions because it costs 1.01x rather than 2.36x on roughly half of
    dedup's runtime, and because `config.py` establishes this score does not separate duplicates
    from form series at any threshold - so paying to shift it buys nothing measurable.

    THE RE-DERIVATION WAS DONE, 2026-08-25, and it says the threshold cannot be derived at all. See
    the note on `dupe_similarity_override` in `config.py`. In short: on the corrected scale, reviewer-
    dismissed clusters run 0.509 to 1.000 and reviewer-kept clusters 0.529 to 1.000, so there is no
    separation to cut at any value.

    WIDENING THIS WINDOW WAS PROPOSED AND REJECTED, on measurement. It looked like the cause of the
    overlap, because 34 of the 39 reviewer-labelled clusters have members longer than 1,500 characters.
    Recomputed at 1500 / 3000 / 6000 / full text over those clusters, the false-positive ceiling only
    falls 1.000 -> 0.995 and the duplicate floor only rises 0.529 -> 0.554: **the overlap survives
    every window**, so the excerpt is not what stops similarity discriminating.

    And the cost is real. Measured over all 82 clusters with stored text on the box:

        window    total    mean/cluster    worst single cluster
          1500     5.3s        65ms              0.8s
          3000    18.4s       224ms              2.9s
          6000    51.9s       633ms             10.8s
          full   142.4s      1736ms             27.5s      <- 27x

    A whole dedup job on the 229-page record runs in 10-12 seconds end to end, so one full-text
    cluster would more than double it. The one thing widening buys is a single false positive falling
    from 1.000 to 0.918 - and it only reaches 0.995 at 3,000 characters, which still passes the 0.99
    gate. So the verdict change costs 27x, not 3.5x, for one cluster. 1500 stays.
    """
    # SORTED, and that is the whole of the argument-order fix. `ratio()` is not symmetric (see the
    # tie-break note above), and `combinations` preserves input order, so without this every pair
    # reaches the matcher in whatever order its rows arrived and scores accordingly. Sorting pins
    # the smaller text as `a` for every pair, which is what makes the result a property of the
    # texts. `min` over the pairs is an aggregate, so ordering the list cannot change anything else.
    excerpts = sorted(mask_dates(text)[:_EXCERPT_CHARS] for text in texts)
    ratios = [
        difflib.SequenceMatcher(None, a, b, autojunk=False).ratio()
        for a, b in itertools.combinations(excerpts, 2)
    ]
    return round(min(ratios), 3) if ratios else 1.0


def _same_dated_kind(i, j, dates, categories, titles) -> bool:
    """Rows ``i`` and ``j`` carry the same KNOWN date and the same known category or title.

    The pair `duplicate_gate`'s primary branch admits, tested on the pair rather than the cluster.
    An absent value is unknown, never a match - two undated rows have told us nothing, and still go
    through the word-set cut as before."""
    if not dates[i] or dates[i] != dates[j]:
        return False
    same_category = bool(categories[i]) and categories[i] == categories[j]
    same_title = bool(titles[i]) and titles[i] == titles[j]
    return same_category or same_title


_LEFT_SIDE = re.compile(r"\b(?:left|lt)\b")
_RIGHT_SIDE = re.compile(r"\b(?:right|rt)\b")
_BOTH_SIDES = re.compile(r"\b(?:bilateral|bilat|both)\b")


def _side(title: str) -> str:
    """``"left"`` or ``"right"`` when a normalised title names exactly one side, else ``""``.

    Whole words only, and never a bare L or R: titles carry physician names, and a middle initial
    is not a side. A bilateral study, or a title naming both sides, has no single side.
    """
    if not title or _BOTH_SIDES.search(title):
        return ""
    left, right = bool(_LEFT_SIDE.search(title)), bool(_RIGHT_SIDE.search(title))
    if left == right:
        return ""
    return "left" if left else "right"


def _comparable_pairs(sides):
    """Every pair of rows ``(i, j)``, ``i < j``, except a left-sided and a right-sided one.

    A left knee MRI and a right knee MRI on one day are two studies, never copies of one. Their text
    is the same template with one word changed, so no similarity score can tell them apart (the
    pairs measured scored 0.97-0.99), and the same date and category send them straight to the
    confirm step. On the live box's records 7 groups paired a left study with a right one, all
    imaging, and reviewers dismissed 6 of them. Only the TITLES' sides are read: a row with no side,
    or both, pairs with anything as before.
    """
    n = len(sides)
    for i in range(n):
        for j in range(i + 1, n):
            if not (sides[i] and sides[j] and sides[i] != sides[j]):
                yield i, j


def _union_pairs(items, jaccard_threshold, cross_date_override):
    """Join every qualifying pair, returning the three union-find structures ``cluster_rows`` reads.

    Extracted from ``cluster_rows`` to keep that function under the cognitive-complexity ceiling.
    Note this MOVES the nesting rather than removing it: the double loop was already at the top
    level of ``cluster_rows``, so the points land here (about 12; fewer since the pairs come from
    ``_comparable_pairs`` as one loop) instead of being destroyed. The gain is that each function is
    separately legible, not that the work got simpler.
    """
    n = len(items)
    sigs = [_sig(it.get("text")) for it in items]
    dates = [_norm(it.get("date")) for it in items]
    categories = [_norm(it.get("category")) for it in items]
    titles = [_norm(it.get("title")) for it in items]
    # TWO structures over the same rows. `parent` is the cluster itself, joined by either branch.
    # `strong` is joined by the CONTENT branch alone, and is what `content_joined` is read from
    # below. It has to be a second structure rather than a tally taken while unioning, because a
    # tally can only see the unions this pass happened to perform: in a cycle one edge is always
    # redundant, and which one that is follows the row order.
    # `dated` is the third, joined by the two SAME-DATE branches alone and never by the content
    # branch, so each of its components carries one date. It is what `admitted_candidates` splits a
    # rejected chain into.
    parent = list(range(n))
    strong = list(range(n))
    dated = list(range(n))

    for i, j in _comparable_pairs([_side(title) for title in titles]):
        # A pair that shares a known date AND a known category or title is exactly what
        # `duplicate_gate`'s primary branch admits, so it goes to the confirm step whatever its
        # words look like. It used to meet the word-set cut below first, and that cut dropped a
        # report delivered twice in DIFFERENT FORMATS - the state PR-2 form and a clinic's own
        # letter of the same visit - because the same facts in different wording share few
        # words. The lead client reviewer reported exactly that; measured over the corpus, only
        # 18% of same-date same-category pairs ever reached the gate (issue #234). The cut
        # guards the quadratic difflib below, which this branch never calls. Precision is the
        # confirm step's: the model reads both and decides, and nothing is auto-accepted here -
        # dissimilar text never clears `dupe_model_override`, so it cannot skip that call.
        if _same_dated_kind(i, j, dates, categories, titles):
            parent[_find(parent, i)] = _find(parent, j)
            dated[_find(dated, i)] = _find(dated, j)
            continue
        # Jaccard first for every other pair, same date or not: it is a set intersection, and it
        # is the cheap gate that keeps the quadratic difflib below off pairs that share nothing.
        if _jaccard(sigs[i], sigs[j]) < jaccard_threshold:
            continue
        if dates[i] == dates[j]:
            parent[_find(parent, i)] = _find(parent, j)
            dated[_find(dated, i)] = _find(dated, j)
        elif not (dates[i] and dates[j]) and _min_difflib(
            [items[i].get("text") or "", items[j].get("text") or ""]
        ) >= (cross_date_override):
            parent[_find(parent, i)] = _find(parent, j)
            strong[_find(strong, i)] = _find(strong, j)

    return parent, strong, dated


def cluster_rows(items, jaccard_threshold=None, cross_date_override=None):
    """Group ``items`` (dicts with at least ``text``, and ``date`` where known) into candidates.

    Returns ``[{"members": [items...], "similarity": float}, ...]`` for clusters of >= 2, in input
    order. ``similarity`` is the min pairwise char-difflib ratio over DATE-MASKED text.

    TWO passes, because the date is the strongest available discriminator and also fallible:

    1. WITHIN a date. A patient who visits one physiotherapist six times produces six near-identical
       forms that are NOT duplicates, and the date is what separates them - a real 7-member candidate
       spanned 7 distinct dates. Rows whose date is unknown share one bucket and are decided on
       content alone, which is the previous behaviour and the right one for records built by the
       aggregate path, where every row carries "-".
    2. Where a date is MISSING, admitted only at ``cross_date_override`` on masked text. A row the
       pipeline could not date pairs on content alone, as it always did.

       TWO KNOWN DATES THAT DIFFER NEVER PAIR, whatever the content says. The senior reviewer,
       2026-12-17, on two of one chiropractor's daily notes offered as a 94% match: "Templated daily
       notes (chiro, PT, acupuncture) from one provider share most of their text, so text similarity
       alone is not enough: never pair documents whose dates of service differ." Measured over the
       1,838 groups of two or more reviewers have answered on the live box (2026-12-18): of the 671
       whose members carry different known dates, 594 were dismissed and 58 kept - false nine times
       in ten, and no similarity band is better (even at 0.99 and above, 100 dismissed against 21
       kept). Of the 1,167 that share one date, 771 were kept. This pass used to admit a cross-date
       pair at a high content score, for the genuine re-scan carrying two transcribed dates; that
       pair exists, and the measurement says the rest of its band does not. The cost is those 58
       groups, about one record in eighteen, against 594 false ones a reviewer no longer answers.

    Each cluster also carries ``parts``: its members split by the same-date joins alone, so every
    part holds one date. A cluster the gate rejects is judged again part by part
    (`admitted_candidates`), because the two passes chain: see there.

    Both thresholds default from config so they are tunable by env.
    """
    settings = get_settings()
    if jaccard_threshold is None:
        jaccard_threshold = settings.dupe_jaccard_threshold
    if cross_date_override is None:
        cross_date_override = settings.dupe_similarity_override
    n = len(items)
    parent, strong, dated = _union_pairs(items, jaccard_threshold, cross_date_override)

    groups: dict[int, list[int]] = {}
    for k in range(n):
        groups.setdefault(_find(parent, k), []).append(k)

    clusters = []
    for members_idx in groups.values():
        if len(members_idx) < 2:
            continue
        members = [items[k] for k in members_idx]
        clusters.append(
            {
                "members": members,
                "similarity": _min_difflib([m.get("text") or "" for m in members]),
                # Content-joined when the content edges ALONE hold this cluster together. That is
                # the provenance `duplicate_gate` needs: the override was already satisfied along a
                # path reaching every member, so re-asking it of the transitive closure - whose
                # minimum no chain longer than one hop can reach - rejects genuine re-scans for a
                # test they cannot pass. False the moment a member hangs off a same-date edge only,
                # because that branch joins without scoring content at all. A same-date edge
                # BESIDE a content path revokes nothing: it adds no member the content did not
                # already reach, and connectivity does not depend on which edge came first.
                "content_joined": len({_find(strong, k) for k in members_idx}) == 1,
                "parts": _parts(items, members_idx, dated),
            }
        )
    return clusters


def _parts(items, members_idx, dated):
    """``members_idx`` grouped by the same-date structure, in input order, groups of two or more."""
    parts: dict[int, list[dict]] = {}
    for k in members_idx:
        parts.setdefault(_find(dated, k), []).append(items[k])
    return [part for part in parts.values() if len(part) >= 2]


_UNKNOWN = {"", "-", "n/a", "none", "unknown"}


def _norm(value) -> str:
    """Lowercased, whitespace-collapsed comparison key; "" for the absent-value sentinels."""
    text = re.sub(r"\s+", " ", str(value or "").strip().lower())
    return "" if text in _UNKNOWN else text


def spans_dates(members) -> bool:
    """Whether a candidate's members carry two or more DIFFERENT known dates.

    Such a candidate is always put to the confirm call, however similar its text: the worker skips
    that call above `dupe_model_override`, and for one date that is right - near-identical text on one
    day has settled it. Across dates it is not, because a visit form filled in again on another day
    is the same template with a few words changed, and it scores as high as a re-scan.

    Measured on the live box's records (one copy per PDF, 2026-10-08): 109 different-date groups had
    skipped the call. Reviewers dismissed 101 of them and kept a copy of 6. Asked now, the model
    (gemini-2.5-flash-lite, the dedup stage's model) rejected 31 of the 101 and confirmed all 6. So
    the call removes about a third of those false groups and, on that sample, no real duplicate.
    An unknown date is not a date here, as everywhere in this module.
    """
    dates = {_norm(m.get("date")) for m in members} - {""}
    return len(dates) >= 2


def duplicate_gate(members, similarity, override=None, content_joined=False) -> bool:
    """Whether a candidate cluster is plausible enough to spend a confirm call on.

    Renamed from ``date_title_gate`` because it no longer looks only at date and title: a shared
    CATEGORY now stands in for a shared title. A name that describes the old rule would mislead the
    next reader, which is how the wrong field gets trusted.

    The rule: one date, plus one title OR one category. Two sub-documents that agree on none of that
    are very likely a recurring form series rather than copies - the dominant false positive on real
    records, where a 7-member candidate spanned 7 distinct dates (repeat visits to one provider on a
    shared form).

    Category is an ALTERNATIVE, never a requirement. It is the least reliable of the three - derived
    from the title plus first-page OCR through a cascade with a low-confidence flag - and as an
    alternative it can only ever ADMIT a pair, so a wrong category cannot hide a duplicate. Requiring
    it would convert a visible false cluster into an invisible missed one, and a missed duplicate
    ships two near-identical paragraphs to a client with nothing on screen to hint at it.

    High content similarity still overrides everything, because a genuine re-scan can legitimately
    carry two different transcribed dates. Measured on 22 live clusters: real duplicates scored 0.994
    and above, the worst false positive 0.823, and the reviewer-confirmed 0.998 pair had two dates.

    Runs BEFORE the model call deliberately: it improves precision AND removes a Vertex call per
    rejected cluster, which matters directly under shared-quota pressure. An absent date, title or
    category is UNKNOWN, never a match - two rows that both say "-" have told us nothing. On records
    built by the aggregate path every row carries "-", so the gate correctly falls back to content
    similarity alone there.
    """
    if override is None:
        override = get_settings().dupe_similarity_override
    dates = {_norm(m.get("date")) for m in members}
    titles = {_norm(m.get("title")) for m in members}
    categories = {_norm(m.get("category")) for m in members}
    same_date = len(dates) == 1 and "" not in dates
    same_title = len(titles) == 1 and "" not in titles
    same_category = len(categories) == 1 and "" not in categories
    if same_date and (same_title or same_category):
        return True
    # `content_joined` says the edges that already cleared `override` on their own content reach
    # every member of this cluster. Testing the CLOSURE minimum as well applies the same threshold
    # twice at two different scopes, and the second is unsatisfiable: in a chain A~B~C the A-C pair
    # was never required to be similar and generally is not. Measured on the box at 0.90, that
    # rejected 21 candidates - 20 of them chains of strong edges, none sharing a date - whose
    # STRONGEST pair had a median of 1.000, byte-identical after date masking.
    #
    # Deliberately a separate branch rather than folding into the line below: the caller in
    # tasks.py still tests `similarity` against `dupe_model_override` to decide whether to SKIP the
    # confirm call, and that one must keep reading the minimum. A chain admitted here has to be
    # adjudicated by the model, never accepted wholesale.
    if content_joined:
        return True
    return similarity is not None and similarity >= override


def admitted_candidates(cluster, override=None) -> list[dict]:
    """The candidates the gate admits from one `cluster_rows` cluster.

    The cluster itself when `duplicate_gate` admits it. Otherwise each of its same-date ``parts``
    that the gate admits on its own, as a candidate of its own: ``members``, its own
    ``similarity``, and ``content_joined`` false (a part is joined on dates, not content).

    WHY: the two passes of `cluster_rows` chain. A therapy or chiropractic series is one form filled
    in at every visit, and its first 1,500 characters are the clinic's header, the patient and the
    diagnoses - the same on every note - so notes of DIFFERENT visits clear the cross-date content
    join with each other. Union-find then carries every same-date pair along: a copy of one visit's
    note, which the gate's first rule admits on its own (one date, one title, one category), ends
    up inside a candidate spanning a dozen dates whose weakest pair scores near 0.2. The gate
    rejects that whole, and the copy with it, without a model call. A reviewer reported exactly
    this: two copies of one daily note (same date, title and category, text 0.91 alike, one of
    them re-faxed) inside a 27-row candidate across many dates, rejected twice.

    A part the gate refuses - and a cluster that is one date and refused - is split once more, by
    CATEGORY (`_by_category`). Within a date the same-date join chains different kinds of document
    whose words overlap, a progress report and the visit's own RFA, and a part holding both
    shares neither one title nor one category, so the gate refused it with the copy of the report
    inside. Measured on the live box after the date split above (2026-10-30, 606 records): 336
    same-date same-kind pairs still hidden that way, 15 of them near-identical copies, 319 of them
    sharing a category. With this split 1,717 of the 1,734 hidden pairs reach the gate again; the
    17 left share only a title across two categories and none is near-identical. It adds 22
    candidates over the 606 records, most of them for the confirm call.

    Each group is judged by the same gate as any candidate, so nothing is admitted here that the
    gate would refuse if the chain had not formed. The rest of a rejected cluster stays rejected,
    as before: in particular its content-only joins across dates are NOT re-offered, because across
    dates high similarity is a visit form filled in again far more often than a re-scan
    (`spans_dates`). The groups are disjoint, so those confirmed from them never share a row.
    """
    members, similarity = cluster["members"], cluster["similarity"]
    if duplicate_gate(members, similarity, override, content_joined=cluster["content_joined"]):
        return [cluster]
    admitted = []
    for part in cluster.get("parts", []):
        # A part that IS the cluster has just been judged; only a smaller one gets the gate again.
        candidate = _gated(part, override) if len(part) < len(members) else None
        if candidate:
            admitted.append(candidate)
        else:
            admitted.extend(_by_category(part, override))
    return admitted


def _gated(members, override):
    """``members`` as a candidate of their own when the gate admits them, else None."""
    similarity = _min_difflib([m.get("text") or "" for m in members])
    if not duplicate_gate(members, similarity, override):
        return None
    return {"members": members, "similarity": similarity, "content_joined": False}


def _by_category(part, override) -> list[dict]:
    """A refused one-date ``part``'s rows of each known category, every group of two or more the
    gate admits, in input order. A group that is the whole part was refused already."""
    groups: dict[str, list[dict]] = {}
    for member in part:
        category = _norm(member.get("category"))
        if category:
            groups.setdefault(category, []).append(member)
    candidates = (
        _gated(group, override) for group in groups.values() if 2 <= len(group) < len(part)
    )
    return [candidate for candidate in candidates if candidate]


# A COPY BEHIND OTHER PAGES. The senior reviewer's error log, 2026-12-17: one progress report was
# in a record twice - alone on three pages, and again inside a five-page row whose first pages are
# other paperwork. Both rows share a date and a category, so the gate sent them to the confirm call,
# but the call reads each member's first `_EXCERPT_CHARS` characters: the longer row's were the
# other paperwork, the model compared two different texts and answered "distinct", and the report
# was summarized twice. Measured on that pair: their excerpts read 0.144 alike from each start
# (`_min_difflib`), and 0.933 from where the copy begins inside the longer row.
#
# So when the confirm call, asked as before (`confirm_cluster`), leaves two or more members out of
# every group and one of them holds another's OPENING further in, it is asked once more about those
# members with that member shown from there (`_second_look`, `_excerpts`): the other member's first
# `_HEAD_WORDS` words, as three-word shingles, are looked for in this member's words, and the window
# that holds the most of them - each counted once, so a repeated header or form label does not
# count twice; at least `_ALIGN_SHARE` of them - places the excerpt, from its first matching word,
# and its block says it starts part-way in. Shingles rather than characters because two scans of
# one page differ in OCR: the reported pair's longest common run of characters was 36. A member
# whose own opening another member shares is not moved, so a report and its re-scan are compared
# from their starts. A group the second look finds is added to what the first found; a second look
# that fails adds nothing.
#
# A SECOND look, not a different first one. Measured on the live box (2026-12-17, the dedup model,
# 73 candidates of 31 finished records that hold such a member; asked twice, the deployed call
# answered the same every time): asking ONCE with the moved excerpts changed 10 verdicts. It found
# 8 groups the deployed call missed - the reported pair, another report copy reviewers had shipped
# twice (0.97 alike once aligned), three groups of General paperwork - but lost 2, one of them a
# real copy a reviewer had removed (a 14-page discharge copy inside a 30-page hospital record,
# both opening on the hospital's header: alike from their starts, so the call saw them as copies).
# Showing each such member from its start AND from further in did not keep it either, and moved
# verdicts on visit series both ways. Asked as before first, nothing found today is lost: on the same 73
# candidates all 52 deployed groups were kept and 8 were added - the reported pair, the 0.97 copy,
# the three General groups, one an earlier run had found, and two pairs reviewers had kept.
_TOKEN = re.compile(r"[A-Za-z0-9]{2,}")
_HEAD_WORDS = 60
_SHINGLE = 3
_ALIGN_SHARE = 0.5
# Fewer distinct shingles than this in an opening is too little to place anything by.
_MIN_SHINGLES = 10


def _shingles(words: list[str]) -> list[tuple[str, ...]]:
    return [tuple(words[k : k + _SHINGLE]) for k in range(len(words) - _SHINGLE + 1)]


def _copy_start(text: str, other: str) -> int | None:
    """The character where ``other``'s opening is found in ``text`` - 0 when ``text`` opens with it
    too - or None when it is not found. See the note above."""
    opening = [m.group().lower() for m in itertools.islice(_TOKEN.finditer(other), _HEAD_WORDS)]
    wanted = set(_shingles(opening))
    if len(wanted) < _MIN_SHINGLES:
        return None
    found = list(_TOKEN.finditer(text))
    shingles = [s if s in wanted else None for s in _shingles([m.group().lower() for m in found])]
    best, best_at = _best_window(shingles, len(opening) - _SHINGLE + 1)
    if best < _ALIGN_SHARE * len(wanted):
        return None
    first = next(k for k in range(best_at, len(shingles)) if shingles[k] is not None)
    return found[first].start()


def _best_window(shingles: list, window: int) -> tuple[int, int]:
    """``(most, start)``: the most DISTINCT wanted shingles any ``window`` consecutive positions
    hold, and the earliest start that holds them. Distinct, so a phrase a document repeats - a
    header, a form's labels - is counted once, however often it comes back."""
    inside: Counter = Counter(s for s in shingles[:window] if s is not None)
    best, best_at = len(inside), 0
    for k in range(1, len(shingles)):
        left = shingles[k - 1]
        right = shingles[k + window - 1] if k + window - 1 < len(shingles) else None
        if left is not None:
            inside[left] -= 1
            if not inside[left]:
                del inside[left]
        if right is not None:
            inside[right] += 1
        if len(inside) > best:
            best, best_at = len(inside), k
    return best, best_at


def _excerpts(members) -> list[tuple[str, bool]]:
    """Each member's excerpt for the second look, and whether it starts part-way into the member
    (see the note above)."""
    texts = [m.get("text") or "" for m in members]
    out = []
    for i, text in enumerate(texts):
        starts = [_copy_start(text, other) for j, other in enumerate(texts) if j != i]
        found = [start for start in starts if start is not None]
        start = 0 if 0 in found else min(found, default=0)
        out.append((text[start : start + _EXCERPT_CHARS], start > 0))
    return out


_PART_WAY = " | excerpt starts part-way into this document"


def _blocks(members, excerpts) -> str:
    return "\n\n---\n\n".join(
        f"[{i}] title: {m.get('title') or '-'} | date: {m.get('date') or '-'}"
        f"{_PART_WAY if part_way else ''}\n{excerpt}"
        for i, (m, (excerpt, part_way)) in enumerate(zip(members, excerpts, strict=True), 1)
    )


def _ask(members, blocks: str, model=None) -> list:
    """The members the dedup model names as copies of one document (>= 2), or []. Raises on any
    failure; each caller decides what a failure means."""
    # Resolved for the backend that answers THIS stage rather than read from classify_model, which
    # dedup shares with categorization. A caller-supplied model still wins, as before.
    model = model or get_settings().model_for_stage("dedup")
    # BOTH halves resolve through `dedup`. A bare `get_provider()` resolves the TRANSPORT through
    # backend_for("summarize") while the model above resolves through backend_for("dedup") - so
    # moving only `dedup` would send the pod's model name over the Gemini transport, and moving
    # only summarize would do the reverse.
    response = provider_for_stage("dedup").generate_structured(
        model=model,
        system=CONFIRM_PROMPT,
        parts=[TextPart(blocks)],
        schema=_CONFIRM_SCHEMA,
        temperature=0.0,
        # Kept at 256: the reply is a short list of indices, and the cap has bounded this call
        # since it was written. The seam sends the field only when set, so it must be passed
        # explicitly rather than inherited.
        max_output_tokens=256,
        stage="dedup",
    )
    data = json.loads((response.text or "").strip())
    idxs = sorted(
        {
            i
            for i in data.get("duplicate_indices", [])
            if isinstance(i, int) and 1 <= i <= len(members)
        }
    )
    confirmed = [members[i - 1] for i in idxs]
    return confirmed if len(confirmed) >= 2 else []


def confirm_cluster(members, model=None):
    """Which of a candidate cluster's ``members`` (dicts with title/date/text) are copies of the SAME
    document. Returns the confirmed sublist (>= 2) or [].

    Fail-safe: on any model/parse error, TRUST the algorithmic candidate (return all members) - a
    broken confirm should surface the group for human review, never silently hide a real duplicate.
    """
    if len(members) < 2:
        return []
    plain = [((m.get("text") or "")[:_EXCERPT_CHARS], False) for m in members]
    try:
        return _ask(members, _blocks(members, plain), model)
    except JobCancelled:
        # NOT a model failure - the reviewer pressed Stop. The provider raises this out of its own
        # cancellable sleep as a cooperative signal meant to unwind to _run's handler - Gemini via
        # the `generate_with_retry` it wraps, vLLM directly - and JobCancelled subclasses Exception,
        # so the broad catch below swallowed it: the
        # log blamed the model for a deliberate user action, in exactly the place an operator
        # looks to ask whether Vertex was rejecting calls, and this unit of work silently took
        # its fallback. Same fix as `llm_classify`, which is where the shape was first found.
        raise
    except Exception as exc:
        logger.warning("dedup confirm failed; trusting the algorithmic candidate: %s", exc)
        return list(members)


def group_similarity(members):
    """The similarity to store for a confirmed group: the min pairwise ratio over ITS members.

    Public because the worker needs it for a group the confirm step carved out of a larger
    candidate.
    The candidate's own `similarity` is the minimum over every member INCLUDING the ones the model
    rejected, so attributing it to a two-member group extracted from a six-member candidate reports
    the divergence of documents that are not in the group.
    """
    return _min_difflib([m.get("text") or "" for m in members])


def confirm_groups(members, model=None):
    """EVERY duplicate group inside one candidate, as ``[[member, ...], ...]`` (each >= 2).

    `confirm_cluster` answers with one sublist, so a candidate holding two unrelated duplicate pairs
    leaves the model two wrong options: lump all four together, or name one pair and let the other
    vanish. The second is a silent recall loss, and it undoes on the quiet exactly what keeping
    `dupe_similarity_override` low was meant to buy - the reviewers' position is that nothing be
    auto-deleted, which makes a missed duplicate cost more than a surfaced one (#213).

    So: ask again about what is left. A proper subset becomes a second question instead of a
    discard, and no response schema has to change.

    TERMINATION. Each accepted group removes at least two members, so the loop cannot run more than
    ``len(members) // 2`` times - the most disjoint groups of two that could exist. The explicit
    no-progress break below is belt-and-braces for a future `confirm_cluster` that returned members
    it was not given: this runs inside a worker job, and a loop here would hang it rather than fail.

    Members are matched by IDENTITY, not by value: `confirm_cluster` returns the very objects it was
    handed, and two rows can carry equal dicts.

    The error fail-safe is inherited unchanged - a broken confirm returns all members, which lands
    here as one group covering the whole candidate and ends the loop. A candidate the model judges
    entirely distinct returns ``[]``, exactly as before.
    """
    groups = []
    remaining = list(members)
    while len(remaining) >= 2:
        confirmed = confirm_cluster(remaining, model=model)
        if len(confirmed) < 2:
            break
        groups.append(confirmed)
        before = len(remaining)
        remaining = [m for m in remaining if not any(m is c for c in confirmed)]
        if len(remaining) >= before:
            break
    return groups + _second_look(remaining, model)


def _second_look(members, model=None) -> list[list]:
    """The groups among ``members`` - the ones the first asking left out of every group - when one
    of them holds another's opening further in, asked with the moved excerpts (see the note above
    `_TOKEN`); [] when none moves. Asked again about what is left, as `confirm_groups` does. A
    failure adds nothing: what the first asking left out stays out, as before. A reviewer's Stop
    propagates."""
    groups: list[list] = []
    remaining = list(members)
    while len(remaining) >= 2:
        excerpts = _excerpts(remaining)
        if not any(part_way for _, part_way in excerpts):
            break
        try:
            confirmed = _ask(remaining, _blocks(remaining, excerpts), model)
        except JobCancelled:
            raise
        except Exception as exc:
            logger.warning("dedup second look failed; nothing is added: %s", exc)
            break
        if len(confirmed) < 2:
            break
        groups.append(confirmed)
        remaining = [m for m in remaining if not any(m is c for c in confirmed)]
    return groups


# How alike two rows' date-masked text must be for `near_copies` to show them against the model's
# answer. The same value as `dupe_similarity_override`'s default, the bar this module already uses
# for "near-identical", but a constant of its own: that setting guards a different question (may
# two DATES join), and moving it must not move this.
NEAR_COPY_SIMILARITY = 0.90

# Diagnostic studies and imaging. The senior reviewer, 2026-10-30, asking for every same-date,
# same-category group to be flagged: "except diagnostics". Two studies of one day share a template
# and differ in a few words, which is exactly what this score cannot tell from a re-scan.
_DIAGNOSTICS = "3"


def near_copies(members, groups, floor=NEAR_COPY_SIMILARITY):
    """The ``members`` that `confirm_groups` left out of every one of its ``groups`` and that are
    near-identical copies of each other anyway, as groups of two or more, in input order.

    Two such members pair when they carry one known date and one known category other than
    diagnostics (3), their titles do not name opposite sides (`_comparable_pairs`), and their
    date-masked text is at least ``floor`` alike. Pairs join transitively. Members are matched by
    identity, as in `confirm_groups`.

    WHY: the senior reviewer, 2026-11-02, still finds 2-3 duplicates per 200+ page record left
    unflagged. Most of those pairs never reached the model at all (the chained-series fault
    `admitted_candidates` fixes). Measured read-only on the live box for the rest (630 records with
    a finished check, candidates rebuilt with the code that made the stored groups):

    - this rule finds 20 pairs the model left out of every group, in 12 records (11 of them 200+
      pages). Both rows were still ticked in all 20, so both were summarized;
    - when a group of one date and one category (not diagnostics) WAS shown, the reviewer kept one
      copy in 114 of 134 decided groups at 0.95+ alike, 25 of 35 at 0.90-0.95 and 40 of 48 at
      0.80-0.90, against 142 of 285 below 0.80.

    The model answers from the first 1,500 characters of each text, and at this similarity there is
    little there to tell two documents apart, so the reviewer gets the question instead: a wrong
    group costs one "Not duplicates" click, a missed one ships the same paragraph twice. Nothing is
    removed either way.

    Diagnostics hold 33 more such pairs and stay out on the senior reviewer's word, although shown
    near-identical diagnostic groups (0.90+) were kept as copies in 41 of 50 decided.
    """
    left = [m for m in members if not any(m is c for group in groups for c in group)]
    parent = list(range(len(left)))
    sides = [_side(_norm(m.get("title"))) for m in left]
    for i, j in _comparable_pairs(sides):
        if _near_copy(left[i], left[j], floor):
            parent[_find(parent, i)] = _find(parent, j)
    found: dict[int, list[dict]] = {}
    for k, member in enumerate(left):
        found.setdefault(_find(parent, k), []).append(member)
    return [group for group in found.values() if len(group) >= 2]


def _near_copy(a, b, floor) -> bool:
    """One known date, one known category other than diagnostics, and text ``floor`` alike."""
    date, category = _norm(a.get("date")), _norm(a.get("category"))
    if not date or date != _norm(b.get("date")):
        return False
    if not category or category == _DIAGNOSTICS or category != _norm(b.get("category")):
        return False
    return _min_difflib([a.get("text") or "", b.get("text") or ""]) >= floor
