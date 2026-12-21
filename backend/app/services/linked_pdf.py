"""Linked combined-PDF export: the MRR summary letter followed by the full source record.

`build_linked_pdf` renders the summary letter natively with PyMuPDF (a borderless two-column
table: date | linked-title + body), appends the entire uploaded source PDF, and adds an internal
GOTO link from each summary's title to that sub-document's first source page.

Link placement is deterministic. Each title is rendered with a unique element id (``t{index}``),
and PyMuPDF's Story reports where it laid that element out -- its rectangle(s) and page -- via
element_positions during rendering. We union those rectangles per title-and-page and drop the link
there. This needs no colour detection or title text matching, so every title on every page is
linked, including a title that wraps across a page break (it reports a rect on each page, and each
gets its own hotspot to the same target).

Why native PyMuPDF (not a docx->PDF conversion): it reproduced the reference layout most
faithfully and needs no extra dependency.
"""

import html
import io
from datetime import datetime

import pymupdf

from app.services.pdf_join import insert_pages
from app.services.reporting import (
    CONCLUSION,
    NO_PERTINENT_RECORDS,
    REVIEW_HEADING,
    ReportDetails,
    title_separator,
    accounting_sentences,
    date_label,
    entry_body_segments,
    header_lines,
    intro_sentence,
    parsed_date,
    summary_intro,
)

_TITLE_COLOR = "#0000EE"  # link-blue for the clickable titles (CSS)
_LETTER = pymupdf.paper_rect("letter")  # 612 x 792 pt
_CONTENT = pymupdf.Rect(72, 90, _LETTER.width - 72, _LETTER.height - 72)


def _inline_html(text: str, *, whole_bold: bool = False) -> str:
    """One entry body as HTML, in the same two tiers the Word renderer uses.

    `entry_body_segments` makes every emphasis decision; this only chooses the tags. The
    two renderers producing the same deliverable in two formats and disagreeing about its
    formatting is a defect this module has already shipped three times (#115, #158, #268),
    so the classification is not repeated here."""
    out = []
    for chunk, bold, italic, underline in entry_body_segments(text, whole_bold=whole_bold):
        # A newline is only whitespace in HTML, which is how a deposition used to print as one
        # block. Word turns the same "\n" into a line break, so both show the paragraph gap.
        esc = html.escape(chunk).replace("\n", "<br/>")
        if underline:
            esc = f"<u>{esc}</u>"
        if italic:
            esc = f"<i>{esc}</i>"
        if bold:
            esc = f"<b>{esc}</b>"
        out.append(esc)
    return "".join(out)


def _sort_key(entry: dict):
    """Undated LAST, matching build_mrr_document - see the note there. Both renderers share
    `parsed_date` so the two cannot drift: they produce the same deliverable in two formats and a
    reviewer compares them side by side."""
    return parsed_date(entry) or datetime.max


# One blank line, the PDF's twin of the empty paragraphs `build_mrr_document` puts after the opening
# paragraph and the summary intro. A non-breaking space, because Story collapses an EMPTY paragraph
# to its margin alone. Measured on a rendered letter: 6.6pt between the intro and the summary line
# before, 14.6pt with `<p></p>` (not a line), 27.8pt with this (one line).
_BLANK_LINE = "<p>&#160;</p>"


def _nothing_pertinent() -> str:
    """In place of the entries when nothing in the record was ticked for summary: the same
    sentence the Word letter carries (`reporting.NO_PERTINENT_RECORDS`), justified, then a blank
    line."""
    return f"<p class='intro'>{html.escape(NO_PERTINENT_RECORDS)}</p>{_BLANK_LINE}"


def _summary_html(entries, num_pages, qme_or_ame, details) -> str:
    """Render the summary letter's body. The patient identity is deliberately NOT a parameter: it
    goes on the running header, which `_draw_running_header` paints onto the rendered pages."""
    rows = []
    for i, e in enumerate(entries):
        # id='t{i}' lets Story report this title's rendered rect (see _render_summary_pdf).
        # A HANGING-INDENT PARAGRAPH, not a table row. Story cannot split a table row across a
        # page break: an entry taller than the space left is CLIPPED, and one taller than a whole
        # page renders nothing at all while `place` never reports itself finished. Measured on the
        # shape this used to emit - a 90-sentence body in one row kept 72 of 90 sentences, and a
        # 120-sentence body kept none over 31 pages. The same body as a hanging-indent paragraph
        # keeps all 90 with the date still at x=84 and the body at x=174, i.e. the two-column look
        # this markup existed for, unchanged.
        #
        # Word keeps its two-column TABLE, and that is not drift: python-docx writes a real Word
        # table and Word splits rows across pages by itself. Only Story cannot.
        # A diagnostic study or an operative report is bold throughout - date, separator and body
        # as well as the title, which is bold here for every entry because it is the link. Same
        # tier as Word.
        whole_bold = bool(e.get("boldThroughout"))
        date_html = html.escape(date_label(e))
        separator = html.escape(title_separator(e["linkTitle"]))
        if whole_bold:
            date_html, separator = f"<b>{date_html}</b>", f"<b>{separator}</b>"
        content = (
            f"<a class='ln' id='t{i}'>{html.escape(e['linkTitle'])}</a>"
            f"{separator}"
            f"{_inline_html(e['summaryText'], whole_bold=whole_bold)}"
        )
        # The patient's earlier record already covered this entry: the same yellow behind its
        # text as Word's highlight, so an editor reading either format sees it may be skipped.
        if e.get("reviewedBefore"):
            date_html = f"<span class='seen'>{date_html}</span>"
            content = f"<span class='seen'>{content}</span>"
        rows.append(f"<p class='e'><span class='d'>{date_html}</span>{content}</p>")
    # The same two sentences the Word renderer emits, from the same builder, bold to match
    # it - and the excluded-type list left PLAIN beneath them, which is the contrast the
    # reference documents carry. Built here rather than inline because an f-string cannot
    # hold a loop, and the two renderers drifting on this letter is a thing that has
    # happened three times (#115, #158, #268).
    exclusion_text, duplicates_text = accounting_sentences(details.accounting)
    tail_parts = []
    if exclusion_text:
        tail_parts.append(f"<p style='font-weight:bold;'>{html.escape(exclusion_text)}</p>")
        tail_parts += [
            f"<p>{html.escape(document_type)}</p>"
            for document_type in details.accounting.excluded_types
        ]
    if duplicates_text:
        tail_parts.append(f"<p style='font-weight:bold;'>{html.escape(duplicates_text)}</p>")
    tail = "".join(tail_parts)
    return f"""<html><head><style>
      body {{ font-family: 'Times New Roman', serif; font-size: 11pt; }}
      .ttl {{ text-align: center; font-weight: bold; text-decoration: underline; font-size: 12pt; margin: 10pt 0; }}
      .h2 {{ font-weight: bold; text-decoration: underline; font-size: 12pt; }}
      /* Letter paragraphs are RAGGED and the summary bodies are JUSTIFIED - a distinction
         `reporting.py` draws deliberately, with four explicit LEFT assignments against one
         explicit JUSTIFY for the table bodies. A blanket `text-align: justify` here collapsed
         it, so the intro sentence shipped stretched in the .pdf and ragged in the .docx (14.5pt
         apart at the right edge, measured). Only that sentence wraps - REVIEW_HEADING,
         SUMMARY_INTRO and CONCLUSION are one line each, where justify is a no-op - and it is
         the same sentence #115 and #158 each had to correct. */
      p {{ margin: 0 0 8pt 0; }}
      /* The date column, as a hanging indent rather than a table - see the note beside `rows`.
         The body indent and the span width MUST match, or the first line starts in the wrong
         place; 90pt is the old 72px column plus its gutter. */
      .e {{ margin: 0 0 10pt 90pt; text-indent: -90pt; text-align: justify; }}
      .d {{ display: inline-block; width: 90pt; text-align: left; }}
      /* The opening paragraph is justified, as in the Word document - see the note at its
         call site in reporting.build_mrr_document. */
      .intro {{ text-align: justify; }}
      a.ln {{ color: {_TITLE_COLOR}; text-decoration: underline; font-weight: bold; }}
      /* An entry the patient's earlier record already covered: Word's yellow highlight. */
      .seen {{ background-color: #ffff00; }}
    </style></head><body>
      <p class='ttl'>{html.escape(qme_or_ame or " ")}</p>
      <p class='h2'>{html.escape(REVIEW_HEADING)}</p>
      <p class='intro'>{
        html.escape(
            intro_sentence(
                num_pages,
                details.lawfirm,
                attorney_name=details.attorney_name,
                letter_type=details.letter_type,
                letter_date=details.letter_date,
                reviewer_name=details.reviewer_name,
                reviewer_credential=details.reviewer_credential,
            )
        )
    }</p>
      {_BLANK_LINE}
      <p style='font-weight:bold;'>{html.escape(summary_intro(details.lawfirm))}</p>
      {_BLANK_LINE}
      {"".join(rows) or _nothing_pertinent()}
      {tail}
      <p>{html.escape(CONCLUSION)}</p>
    </body></html>"""


def _render_summary_pdf(html_doc: str) -> tuple[pymupdf.Document, dict[int, list]]:
    """Render the letter HTML to a paginated PDF AND capture each title's rendered rect(s) + page.

    Returns (document, title_rects) where title_rects maps a title's index -> [(page, Rect), ...].
    Story's element_positions fires per positioned element during layout: for a title (id='t{i}')
    it emits a zero-width anchor point plus a real rectangle for each word, so we keep the non-empty
    rects and union them per (title, page) into one hotspot for that page.
    """
    story = pymupdf.Story(html=html_doc)
    buf = io.BytesIO()
    writer = pymupdf.DocumentWriter(buf)
    state = {"page": 0}
    raw: dict[tuple, list] = {}  # (title_index, page) -> [Rect]

    def _record(elpos) -> None:
        eid = getattr(elpos, "id", None)
        if not eid or not eid.startswith("t"):
            return
        rect = pymupdf.Rect(elpos.rect)
        if rect.width > 0.5 and rect.height > 0.5:  # skip the zero-width inline anchor point
            raw.setdefault((int(eid[1:]), state["page"]), []).append(rect)

    more = 1
    while more:
        dev = writer.begin_page(_LETTER)
        more, _ = story.place(_CONTENT)
        story.element_positions(_record, {})
        story.draw(dev)
        writer.end_page()
        state["page"] += 1
    writer.close()

    title_rects: dict[int, list] = {}
    for (idx, page), rects in raw.items():
        union = rects[0]
        for r in rects[1:]:
            union |= r
        title_rects.setdefault(idx, []).append((page, union))
    return pymupdf.open(stream=buf.getvalue(), filetype="pdf"), title_rects


def _draw_running_header(summary_doc, patient_name, patient_dob):
    """The same two identifying lines the Word header carries, plus a page number from page 2.

    The lines come from `reporting.header_lines` rather than being written here, because they had
    already drifted: this renderer labelled the date of birth and the Word one did not, so the two
    deliverables named the patient differently on every page. Word gets the same shape through a
    separate first-page header and a PAGE field.
    """
    re_line, dob_line = header_lines(patient_name, patient_dob)
    for i in range(summary_doc.page_count):
        text = f"{re_line}\n{dob_line}" + ("" if i == 0 else f"\nPage {i + 1}")
        summary_doc[i].insert_textbox(
            pymupdf.Rect(72, 30, 400, 88), text, fontsize=10, fontname="tiro"
        )


def build_linked_pdf(
    source_path,
    entries,
    num_pages,
    patient_name,
    patient_dob,
    qme_or_ame,
    *,
    details: ReportDetails | None = None,
) -> bytes:
    """Build the combined linked PDF as bytes.

    ``entries``: dicts of {summaryDate, linkTitle, summaryText, startPage}, where ``startPage`` is
    the sub-document's first page in the SOURCE (1-based). Entries are sorted chronologically here
    (mirrors build_mrr_document). The summary letter is placed first, then the full source; each
    title links to combined page ``summary_pages + startPage - 1``.
    """
    entries = sorted(entries, key=_sort_key)

    summary_doc, title_rects = _render_summary_pdf(
        _summary_html(entries, num_pages, qme_or_ame, details or ReportDetails())
    )
    _draw_running_header(summary_doc, patient_name, patient_dob)
    summ_n = (
        summary_doc.page_count
    )  # summary pages come first, so their indices == combined indices

    combined = pymupdf.open()
    combined.insert_pdf(summary_doc)  # summary letter first
    source_doc = pymupdf.open(source_path)
    # The record's own pages. Through `pdf_join` because a record that arrived as a filled-in form
    # can carry a form field pointing at an object the file does not hold, and a plain join dies on
    # it - which reached the senior reviewer as "Export failed" on the zip.
    insert_pages(combined, source_doc)

    # Link each title (by index) to its source page, at the rect(s) Story reported for it.
    for i, entry in enumerate(entries):
        target = summ_n + (int(entry["startPage"]) - 1)
        for page, rect in title_rects.get(i, []):
            combined[page].insert_link(
                {
                    "kind": pymupdf.LINK_GOTO,
                    "page": target,
                    "from": rect,
                    "to": pymupdf.Point(0, 0),  # top of the target page (PyMuPDF top-left origin)
                }
            )

    result = combined.tobytes()
    combined.close()
    summary_doc.close()
    source_doc.close()
    return result
