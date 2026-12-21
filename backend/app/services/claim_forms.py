"""A provider's bill, read from the page rather than from its title.

A HEALTH INSURANCE CLAIM FORM - the CMS-1500 a provider bills on, the hospital's UB-04 - is not a
record of care, and reviewers leave it out. `classification` has filed one General since #798, but
only when the segmenter's TITLE names the form. A reviewer, 2026-12-21: "This is still an issue
where AI marks health insurance claim form and in this case, mistakes it for something else" - his
page was a CMS-1500 titled "Daily Patient Treatment Report", so no title rule could see it, and the
cascade filed it 1 and ticked it for summary. The page itself is unmistakable: the form prints its
own name and the committee that approves it across the top, and carries the form's id.

MEASURED, read-only on the live box (2026-12-21), over the newest draft of all 1,135 records with a
finished segment job and the reviewer rows beside them. 607 of 185,950 pages print a claim form.
Draft rows where EVERY page does:

    475 rows   the title names the form too   - already General, nothing changes
     21 rows   the title does not             - what this adds

Of those 21 the model had filed 18 General itself; the other three are the complaint (two filed 1
and one 13, all ticked). What the reviewers did with all 21: 17 left as their own untouched General
row, one unticked by hand, and three merged into the visit beside them. NONE was kept as its own
ticked entry, so nothing measured is lost by filing them General - which starts unticked and can
still be merged up.

Every page must print it. A claim-form page INSIDE a longer row (47 rows) is a bill stapled to a
report, and the report is the document; a row that merely opens on one (4 rows) is left to the
cascade as well.
"""

import re

# The form's printed name and the committee line under it, and the form ids - "HCFA" is the
# CMS-1500's older name, UB-04 and UB-92 the hospital's. The id alone is enough: 13 of the 21 rows
# the rule adds were read that way, from a page whose top line OCR had mangled.
_PRINTED_NAME = re.compile(
    r"HEALTH\s+INSURANCE\s+CLAIM\s+FORM|NATIONAL\s+UNIFORM\s+CLAIM\s+COMMITTEE",
    re.IGNORECASE,
)
_FORM_ID = re.compile(
    r"\bCMS[\s-]?1500\b|\bCMS[\s-]?1450\b|\bUB[\s-]?0?4\b|\bUB[\s-]?92\b|\bHCFA[\s-]?1500\b",
    re.IGNORECASE,
)

# How much of the page is the top of it. The form's name, its committee line and its id are all
# printed in the first inch; further down, "CMS-1500" is as likely to be a sentence about billing
# in a letter.
HEADER_CHARS = 1200

# What the row is called once the pages have spoken, so the screen does not carry the name the
# segmenter read off the wrong thing. The form's own printed name, in the case the other rows of
# the identification step use.
CLAIM_FORM_TITLE = "Health Insurance Claim Form"


def is_a_claim_form(text: str | None) -> bool:
    """Does this page print a health insurance claim form at the top?"""
    head = " ".join((text or "")[:HEADER_CHARS].split())
    return bool(_PRINTED_NAME.search(head) or _FORM_ID.search(head))
