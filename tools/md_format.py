"""Shared layout constants for the per-page gallery in converted Markdown.

The gallery sits at the end of every converted file:

    ## Page images and analysis

    **Page 1**

    ![Page 1](<Name_media/p01.png>)

    <analysis prose for page 1>

    **Page 2**
    ...

Each page entry is a bold page label, blank line, the image link, blank line,
then the analysis as a plain paragraph (no leading marker).
"""

import re

HEADING = "## Page images and analysis"

#: The gallery heading line, e.g. "## Page images and analysis".
HEADING_RE = re.compile(r"^" + re.escape(HEADING) + r"\s*$", re.M)

#: Page label line, e.g. "**Page 12**" or "**PDF page 12**".
PAGE_LABEL_RE = re.compile(r"^\*\*(?:Page|PDF page) \d+\*\*\s*$")

#: Markdown image link to a rendered page, e.g. ![Page 3](<Foo_media/p03.png>).
LINK_RE = re.compile(r"^!\[[^\]]*\]\(<([^>]*)/p(\d+)\.png>\)\s*$")


def body_text(text):
    """The document body, i.e. everything before the page gallery."""
    m = HEADING_RE.search(text)
    return text if not m else text[: m.start()]


def analysis_at(lines, i):
    """Return (line_index, analysis_text) for the entry whose link is at lines[i].

    The analysis is the first non-blank line after the link that is not a page
    label and not a heading. Returns (None, None) when there is no analysis.
    """
    j = i + 1
    while j < len(lines) and not lines[j].strip():
        j += 1
    if j >= len(lines):
        return None, None
    line = lines[j]
    if PAGE_LABEL_RE.match(line) or line.lstrip().startswith("#"):
        return None, None
    return j, line.strip()


def is_analysed(block):
    """True when an analysis block carries real prose (not a stub)."""
    return bool(block) and len(str(block).strip()) >= 25
