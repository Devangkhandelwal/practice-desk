"""Split an extracted document into small, citable chunks.

Chunk kinds
-----------
clause     a numbered clause or paragraph of prose, with its heading path
           ("13. Schedule C: ... > 13.2 Operative requirement") as `section`
box        one side-by-side box (e.g. SUPPLIER / BILLED FROM) with its heading
table_row  one table row, written as "Header: value | Header: value"
party      what the document prints about one party, in role terms, e.g.
           "Manufacturer (as printed): X. No GSTIN is printed for this party."
           This keeps seller / manufacturer / bill-to / registrant apart.
warning    an extraction warning (e.g. total mismatch)
review     a region flagged for review (low-confidence OCR, handwriting)

Every chunk has page_no (1-based), bbox and text, so any search hit can be
shown on the original page. Chunks are small (a clause, a row), so search
matches a specific line instead of a whole page.
"""

import hashlib
import re

MAX_CHUNK_CHARS = 700
MIN_CHUNK_CHARS = 12

_TOP_HEADING = re.compile(r"^(\d{1,2})\.\s+\S.{0,90}$")                 # "13. Schedule C: ..."
_SUB_HEADING = re.compile(r"^\d{1,2}(?:\.\d{1,2})+\.?\s+[A-Z][^.]{0,70}$")  # "13.2 Operative requirement"

ROLE_NAMES = {
    "seller": "Seller / supplier (billed from)",
    "bill_to": "Buyer / bill-to party",
    "ship_to": "Consignee / ship-to party",
    "manufacturer": "Manufacturer",
    "gst_registrant": "GST registrant (holder of this registration)",
}


def _union(boxes):
    return [min(b[0] for b in boxes), min(b[1] for b in boxes),
            max(b[2] for b in boxes), max(b[3] for b in boxes)]


def dedupe_key(kind: str, text: str) -> str:
    """Same key = same content. For prose, clause numbers are ignored so the
    agreement's repeated boilerplate in 24 sections collapses to one hit."""
    normalised = text.lower()
    if kind == "clause":
        normalised = re.sub(r"\d+", "", normalised)
    normalised = re.sub(r"[^a-z0-9]+", " ", normalised).strip()
    return hashlib.sha1(normalised.encode("utf-8")).hexdigest()[:16]


def _is_upper_heading(text: str) -> bool:
    letters = [c for c in text if c.isalpha()]
    return (3 <= len(letters) and len(text) <= 45 and ":" not in text
            and sum(c.isupper() for c in letters) / len(letters) >= 0.8)


def build_chunks(pages: list[dict], extraction: dict) -> list[dict]:
    chunks: list[dict] = []
    ordinal: dict[int, int] = {}

    def add(page_no, kind, section, text, bbox):
        text = re.sub(r"\s+", " ", text).strip()
        if len(text) < MIN_CHUNK_CHARS:
            return
        ordinal[page_no] = ordinal.get(page_no, 0) + 1
        chunks.append({"page_no": page_no, "ord": ordinal[page_no], "kind": kind,
                       "section": section, "text": text, "bbox": [round(v, 1) for v in bbox],
                       "dedupe_key": dedupe_key(kind, text)})

    repeated = _repeated_lines(pages)
    top_heading = None
    sub_heading = None
    for page in pages:
        page_no = page["page_no"]
        for block in page["blocks"]:
            if block["kind"] == "table":
                continue                 # rows come from extraction["tables"] below
            if block["kind"] == "columns":
                _box_chunks(block, page_no, add)
                continue

            paragraph, boxes = [], []

            def flush():
                if paragraph:
                    section = " > ".join(h for h in (top_heading, sub_heading) if h)
                    for piece, piece_boxes in _split_long(paragraph, boxes):
                        add(page_no, "clause", section or None, piece, _union(piece_boxes))
                paragraph.clear()
                boxes.clear()

            for line in block["lines"]:
                text = line["text"].strip()
                if _line_key(text) in repeated:
                    continue             # running page header / footer
                if _TOP_HEADING.match(text) and not text.endswith("."):
                    flush()
                    top_heading, sub_heading = text, None
                elif _SUB_HEADING.match(text):
                    flush()
                    sub_heading = text
                elif _is_upper_heading(text):
                    flush()
                    sub_heading = text
                else:
                    paragraph.append(text)
                    boxes.append(line["bbox"])
            flush()

    for table in extraction.get("tables", []):
        for row in table["rows"]:
            parts = [f"{name}: {value}" for name, value in row["cells"].items() if value]
            add(row["page"], "table_row", "Table: " + " | ".join(table["columns"])[:200],
                " | ".join(parts), row["bbox"])

    for party in extraction.get("parties", []):
        name = party.get("name")
        if not name:
            continue
        role = ROLE_NAMES.get(party["role"], party["role"])
        text = f"{role} as printed on this document: {name['value']}."
        gstin = party.get("gstin")
        if gstin:
            validity = "matches" if gstin.get("format_valid") else "does NOT match"
            text += (f" GSTIN printed for this party: {gstin['value']} ({validity} the GSTIN format;"
                     f" read from {gstin['source']}).")
        else:
            text += " No GSTIN is printed for this party on this document."
        add(name["page"], "party", f"Parties: {role}", text, name["bbox"])

    for warning in extraction.get("warnings", []):
        add(warning["page"], "warning", "Extraction warning", warning["message"], warning["bbox"])

    for flag in extraction.get("review_flags", []):
        reading = flag.get("vision_text") or flag.get("ocr_text") or ""
        status = "needs review" if flag.get("needs_review") else "read by the vision model"
        add(flag["page"], "review", "Flagged region",
            f"Flagged region ({flag['type'].replace('_', ' ')}, {status}): OCR read '{flag.get('ocr_text')}'"
            + (f"; vision model read '{flag['vision_text']}'" if flag.get("vision_text") else "")
            + (f" — {reading}" if not reading else ""),
            flag["bbox"])
    return chunks


def _line_key(text: str) -> str:
    return re.sub(r"\d+", "#", text.lower()).strip()


def _repeated_lines(pages: list[dict]) -> set[str]:
    """Running headers and footers: among the first two and last two lines
    of each page, those that repeat on at least half the pages of a 3+ page
    document (digits ignored: "Page 3 of 24", "section 13"). They are not
    content and would pollute every section. Only the page edges are
    considered, so a heading such as "13.2 Operative requirement" that
    recurs in every section is kept."""
    if len(pages) < 3:
        return set()
    counts: dict[str, int] = {}
    for page in pages:
        lines = [line["text"] for block in page["blocks"] for line in block["lines"]]
        edges = {_line_key(text) for text in lines[:2] + lines[-2:]}
        for key in edges:
            counts[key] = counts.get(key, 0) + 1
    return {key for key, count in counts.items() if count >= len(pages) / 2}


def _box_chunks(block: dict, page_no: int, add) -> None:
    """A columns block: one chunk per column (box), its heading as section."""
    # Rebuild the columns from cell positions: cells left of the gutter vs right.
    cells = [cell for line in block["lines"] for cell in line["cells"]]
    if not cells:
        return
    split_x = _gutter_x(cells)
    columns = [[c for c in cells if c["bbox"][2] <= split_x], [c for c in cells if c["bbox"][2] > split_x]]
    for column in columns:
        if not column:
            continue
        heading = column[0]["text"] if _is_upper_heading(column[0]["text"]) else None
        body = column[1:] if heading else column
        if body:
            add(page_no, "box", heading, "; ".join(c["text"] for c in body), _union([c["bbox"] for c in column]))


def _gutter_x(cells) -> float:
    """The widest horizontal gap between cell spans: the gutter between boxes."""
    spans = sorted((c["bbox"][0], c["bbox"][2]) for c in cells)
    best_gap, best_x = -1.0, spans[-1][1]
    reach = spans[0][1]
    for start, end in spans[1:]:
        if start - reach > best_gap:
            best_gap, best_x = start - reach, (start + reach) / 2
        reach = max(reach, end)
    return best_x


def _split_long(lines: list[str], boxes: list[list[float]]):
    """Keep clauses whole unless they are very long; then split between lines."""
    piece, piece_boxes, length = [], [], 0
    for text, box in zip(lines, boxes):
        if piece and length + len(text) > MAX_CHUNK_CHARS:
            yield " ".join(piece), piece_boxes
            piece, piece_boxes, length = [], [], 0
        piece.append(text)
        piece_boxes.append(box)
        length += len(text) + 1
    if piece:
        yield " ".join(piece), piece_boxes
