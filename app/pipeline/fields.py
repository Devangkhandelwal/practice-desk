"""From laid-out pages to structured data: tables, invoice fields, parties,
references, and warnings.

Everything here is generic: it looks for common accounting labels
("Invoice no", "Bill to", "GSTIN", "Amount due", ...) and table headers
("Description", "Qty", "Rate", "Amount", ...). Nothing is specific to the
demo documents.

Every value we return is a "sourced value":
    {"value", "document_id", "page" (1-based), "bbox", "anchor", "source"}
where anchor is the exact text we read it from, so a reviewer can verify it.

Rules we keep on purpose:
- A value that is not printed is None (null), never 0.
- A GSTIN is reported exactly as printed, with format_valid true/false.
  It is never corrected and never copied from one party to another.
- A total that does not match the rows is reported as a warning. We never
  "fix" the printed total.
"""

import re
from datetime import date
from decimal import Decimal, InvalidOperation

from app.pipeline.layout import Block, Cell, Line, round_box

# ----------------------------------------------------------- small parsers

_MONEY = re.compile(r"\(?-?\s*(?:[A-Z]{3}\s*|[₹$€£]\s*)?-?\d[\d,]*(?:\.\d{1,2})?\)?")
_MONEY_AT_END = re.compile(r"(\(?-?(?:[₹$€£]\s*)?-?\d[\d,]*\.\d{2}\)?)\s*\.?$")
_QUANTITY = re.compile(r"^(-?\d+(?:\.\d+)?)\s*([A-Za-z]{1,6})?$")

# 15 characters: 2-digit state code, 10-character PAN, entity number, 'Z', check character.
GSTIN_FORMAT = re.compile(r"^\d{2}[A-Z]{5}\d{4}[A-Z][A-Z0-9]Z[A-Z0-9]$")

CURRENCY_CODES = ["INR", "USD", "EUR", "GBP", "AED", "SGD", "AUD", "CAD", "JPY", "CHF"]
CURRENCY_SYMBOLS = {"₹": "INR", "$": "USD", "€": "EUR", "£": "GBP"}

_MONTHS = {name: number for number, name in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}
_DATE_PATTERNS = [
    # 02 Dec 2026 / 2 December 2026
    (re.compile(r"\b(\d{1,2})\s+([A-Za-z]{3,9})\.?\s+(\d{4})\b"), "dmy_name"),
    # Dec 2, 2026
    (re.compile(r"\b([A-Za-z]{3,9})\.?\s+(\d{1,2}),\s*(\d{4})\b"), "mdy_name"),
    # 2026-12-02
    (re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b"), "iso"),
    # 02/12/2026 or 02-12-2026 (read as day/month: the Indian convention)
    (re.compile(r"\b(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})\b"), "dmy"),
]


def parse_money(text: str) -> Decimal | None:
    """'1,240.00' -> 1240.00, '(94.00)' -> -94.00, 'INR 300.00' -> 300.00."""
    cleaned = text.strip()
    negative = cleaned.startswith("(") and cleaned.endswith(")")
    cleaned = re.sub(r"[A-Z]{3}|[₹$€£(),\s]", "", cleaned)
    if not cleaned or not re.fullmatch(r"-?\d+(?:\.\d+)?", cleaned):
        return None
    try:
        value = Decimal(cleaned)
    except InvalidOperation:
        return None
    return -value if negative else value


def parse_quantity(text: str) -> tuple[Decimal | None, str | None]:
    """'45 KG' -> (45, 'KG'); '3' -> (3, None)."""
    match = _QUANTITY.match(text.strip().replace(",", ""))
    if not match:
        return None, None
    return Decimal(match.group(1)), match.group(2)


def parse_date(text: str) -> tuple[str, str] | None:
    """Return (ISO date, matched text) for the first date in text, or None."""
    for pattern, kind in _DATE_PATTERNS:
        for match in pattern.finditer(text):
            try:
                if kind == "dmy_name":
                    month = _MONTHS.get(match.group(2)[:3].lower())
                    parsed = date(int(match.group(3)), month, int(match.group(1))) if month else None
                elif kind == "mdy_name":
                    month = _MONTHS.get(match.group(1)[:3].lower())
                    parsed = date(int(match.group(3)), month, int(match.group(2))) if month else None
                elif kind == "iso":
                    parsed = date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
                else:
                    parsed = date(int(match.group(3)), int(match.group(2)), int(match.group(1)))
            except ValueError:
                parsed = None
            if parsed is not None:
                return parsed.isoformat(), match.group(0)
    return None


def to_number(value: Decimal | None) -> float | int | None:
    if value is None:
        return None
    if value == value.to_integral_value() and "." not in str(value):
        return int(value)
    return float(value)


# --------------------------------------------------------- sourced values


class Source:
    """Where text came from: used to build sourced values."""

    def __init__(self, document_id: str, page_no: int, page_source: str):
        self.document_id = document_id
        self.page_no = page_no
        self.page_source = page_source   # "text" | "ocr" | "vision"

    def value(self, value, bbox, anchor: str, origin: str | None = None, **extra) -> dict:
        """origin: where the words came from if known ("text", "ocr", "vision")."""
        result = {
            "value": value,
            "document_id": self.document_id,
            "page": self.page_no,
            "bbox": round_box(bbox),
            "anchor": anchor,
            "source": origin or self.page_source,
        }
        result.update(extra)
        return result


# ------------------------------------------------------------ label logic

def _label_value(cell_text: str) -> tuple[str, str] | None:
    """Split 'Legal name: Northforge Steelworks' into ('legal name', 'Northforge Steelworks')."""
    if ":" not in cell_text:
        return None
    label, _, value = cell_text.partition(":")
    label = label.strip().lower()
    value = value.strip()
    if not label or not value or len(label) > 40:
        return None
    return label, value


def is_heading(text: str) -> bool:
    """Short, mostly upper-case, no colon, no digits: 'SUPPLIER / BILLED FROM'."""
    stripped = text.strip()
    if not stripped or ":" in stripped or len(stripped) > 45 or re.search(r"\d", stripped):
        return False
    letters = [c for c in stripped if c.isalpha()]
    if len(letters) < 3:
        return False
    upper = sum(1 for c in letters if c.isupper())
    return upper / len(letters) >= 0.8


PARTY_HEADINGS = [
    # (role, words that mark a section heading for that role). Order matters:
    # "billed from" must be checked before "bill to"-style words.
    ("seller", ["supplier", "seller", "vendor", "billed from", "sold by", "from"]),
    ("bill_to", ["bill to", "billed to", "buyer", "customer", "sold to", "invoice to"]),
    ("ship_to", ["ship to", "consignee", "deliver to", "delivery address"]),
    ("gst_registrant", ["registrant", "registration"]),
]
INLINE_PARTY_LABELS = [
    # A party named inside another section, e.g. "Manufacturer: X".
    ("manufacturer", ["manufacturer", "manufactured by", "maker"]),
]
NAME_LABELS = ["legal name", "name", "company", "company name", "business name"]
REFERENCE_LABELS = ["original invoice", "against invoice", "reference invoice", "ref invoice",
                    "original document"]


def _role_for_heading(text: str) -> str | None:
    lowered = text.lower()
    for role, words in PARTY_HEADINGS:
        for word in words:
            if re.search(rf"\b{re.escape(word)}\b", lowered):
                return role
    return None


# --------------------------------------------------------------- tables

COLUMN_ROLES = [
    ("description", ["description", "item", "particulars", "goods", "product", "service", "details"]),
    ("quantity", ["qty", "quantity", "units"]),
    ("unit_price", ["rate", "unit price", "price", "unit cost"]),
    ("amount", ["amount", "taxable", "line total", "value", "total"]),
]


def _column_role(header: str) -> str | None:
    lowered = header.lower()
    for role, words in COLUMN_ROLES:
        if any(re.search(rf"\b{re.escape(word)}", lowered) for word in words):
            return role
    return None


def _is_header_line(line: Line) -> bool:
    """A table header: mostly text cells, at most one amount-looking cell."""
    amounts = sum(1 for cell in line.cells if parse_money(cell.text) is not None)
    return amounts <= 1 and len(line.cells) >= 2


def _assign_to_columns(line: Line, header_cells: list[Cell]) -> list[list[Cell]]:
    """Put each cell of a data row under the header column it overlaps most
    (or the nearest one), keeping header -> row relationships."""
    slots: list[list[Cell]] = [[] for _ in header_cells]
    for cell in line.cells:
        best_index, best_score = 0, None
        for index, header in enumerate(header_cells):
            overlap = min(cell.bbox[2], header.bbox[2]) - max(cell.bbox[0], header.bbox[0])
            centre_distance = abs((cell.bbox[0] + cell.bbox[2]) / 2 - (header.bbox[0] + header.bbox[2]) / 2)
            # Prefer real overlap; otherwise the closest centre.
            score = (1, overlap) if overlap > 0 else (0, -centre_distance)
            if best_score is None or score > best_score:
                best_index, best_score = index, score
        slots[best_index].append(cell)
    return slots


TOTAL_KEYWORDS = {
    "total": ["amount due", "grand total", "total due", "invoice total", "total amount", "balance due",
              "printed total", "total payable", "net payable"],
    "page_subtotal": ["page subtotal", "page total", "carried forward"],
    "subtotal": ["subtotal", "sub-total", "sub total", "net taxable", "taxable value", "net amount",
                 "total before tax"],
    "charge": ["igst", "cgst", "sgst", "utgst", "gst", "vat", "tax", "handling", "freight", "shipping",
               "delivery", "discount", "round off", "rounding", "charges", "fee", "cess"],
}


def classify_summary_label(label: str) -> str | None:
    lowered = label.lower()
    # Order: the most specific kinds first ("page subtotal" before "subtotal").
    for kind in ("page_subtotal", "total", "subtotal", "charge"):
        for word in TOTAL_KEYWORDS[kind]:
            if re.search(rf"\b{re.escape(word)}\b", lowered):
                return kind
    if re.search(r"\btotal\b", lowered):
        return "total"
    return None


def extract_structure(pages: list[dict], document_id: str) -> dict:
    """pages: [{"page_no", "source", "blocks": [Block, ...]}] in page order."""
    tables = []
    line_items = []
    summary_lines = []
    parties: dict[str, dict] = {}
    references = []
    labelled: dict[str, dict] = {}       # first occurrence of each label
    first_page_lines = []

    previous_header = None
    for page in pages:
        source = Source(document_id, page["page_no"], page["source"])
        item_row_lines = set()

        for block_index, block in enumerate(page["blocks"]):
            if block.kind == "table":
                table, previous_header = _read_table(block, source, previous_header)
                if table is not None:
                    tables.append(table)
                    for row in table["rows"]:
                        item = _line_item(row, table["column_roles"], source)
                        if item is not None:
                            line_items.append(item)
                            item_row_lines.add(id(row["_line"]))

        _collect_parties(page["blocks"], source, parties)

        for block in page["blocks"]:
            for line in block.lines:
                if page["page_no"] == 1:
                    first_page_lines.append((line, source))
                if id(line) in item_row_lines:
                    continue
                _collect_summary(line, source, summary_lines)
                for cell in line.cells:
                    pair = _label_value(cell.text)
                    if pair is None:
                        continue
                    label, value = pair
                    labelled.setdefault(label, source.value(value, cell.bbox, cell.text, origin=cell.origin))
                    already = any(r["value"] == value for r in references)
                    if any(word in label for word in REFERENCE_LABELS) and not already:
                        references.append(source.value(value, cell.bbox, cell.text, label=label))

    for table in tables:
        for row in table["rows"]:
            row.pop("_line", None)

    document_type = _document_type(first_page_lines, line_items)
    if document_type in INVOICE_LIKE:
        invoice = _invoice_fields(first_page_lines, labelled, parties, line_items, summary_lines)
    else:
        # Not an invoice: every invoice field is unknown (null), not zero.
        invoice = {"invoice_number": None, "date": None, "currency": None, "vendor": None,
                   "total": None, "line_items": []}
    warnings = _check_totals(invoice["line_items"], summary_lines, pages, document_id)
    warnings += _check_row_arithmetic(invoice["line_items"])

    for party in parties.values():
        party.pop("_has_lines", None)

    return {
        "document_type": document_type,
        "invoice": invoice,
        "parties": list(parties.values()),
        "references": references,
        "tables": tables,
        "summary_lines": summary_lines,
        "warnings": warnings,
    }


def _read_table(block: Block, source: Source, previous_header):
    """Return (table dict, header to reuse on a continuation page)."""
    lines = list(block.lines)
    header_line = lines[0] if _is_header_line(lines[0]) else None
    if header_line is not None:
        header_cells = header_line.cells
        lines = lines[1:]
    elif previous_header is not None and len(previous_header) == len(lines[0].cells):
        header_cells = previous_header           # table continues from the last page
    else:
        header_cells = None

    if header_cells is None:
        # No header: keep the rows with positional column names.
        width = max(len(line.cells) for line in lines)
        names = [f"column_{i + 1}" for i in range(width)]
        rows = []
        for line in lines:
            cells = {names[i]: cell.text for i, cell in enumerate(line.cells)}
            rows.append({"cells": cells, "page": source.page_no, "bbox": round_box(line.bbox),
                         "anchor": line.text, "document_id": source.document_id, "_line": line})
        return {"page": source.page_no, "bbox": round_box(block.bbox), "columns": names,
                "column_roles": {}, "rows": rows}, previous_header

    names = [cell.text for cell in header_cells]
    roles = {}
    for name in names:
        role = _column_role(name)
        if role is not None and role not in roles.values():
            roles[name] = role
        elif role == "amount":
            # Several amount-like columns: the rightmost one is the line amount.
            for existing, existing_role in list(roles.items()):
                if existing_role == "amount":
                    del roles[existing]
            roles[name] = role

    rows = []
    for line in lines:
        slots = _assign_to_columns(line, header_cells)
        cells = {names[i]: " ".join(c.text for c in slot) if slot else None
                 for i, slot in enumerate(slots)}
        rows.append({"cells": cells, "page": source.page_no, "bbox": round_box(line.bbox),
                     "anchor": line.text, "document_id": source.document_id, "_line": line,
                     "confidence": min([c.confidence for c in line.cells if c.confidence is not None],
                                       default=None)})
    table = {"page": source.page_no, "bbox": round_box(block.bbox), "columns": names,
             "column_roles": roles, "rows": rows}
    return table, header_cells


def _line_item(row: dict, roles: dict, source: Source) -> dict | None:
    """A table row becomes an invoice line item if the table has a
    description and an amount column and the row has an amount."""
    by_role = {role: row["cells"].get(name) for name, role in roles.items()}
    if "description" not in by_role or "amount" not in by_role:
        return None
    description = by_role.get("description")
    amount = parse_money(by_role["amount"]) if by_role.get("amount") else None
    if amount is None or not description:
        return None
    if classify_summary_label(description) in ("total", "subtotal", "page_subtotal"):
        return None
    quantity, unit = parse_quantity(by_role["quantity"]) if by_role.get("quantity") else (None, None)
    unit_price = parse_money(by_role["unit_price"]) if by_role.get("unit_price") else None
    return {
        "description": description,
        "quantity": to_number(quantity),
        "unit": unit,
        "unit_price": to_number(unit_price),
        "amount": to_number(amount),
        "cells": row["cells"],
        "document_id": source.document_id,
        "page": source.page_no,
        "bbox": row["bbox"],
        "anchor": row["anchor"],
        "source": source.page_source,
        "confidence": row.get("confidence"),
    }


def _collect_summary(line: Line, source: Source, summary_lines: list) -> None:
    """Lines like 'Subtotal: INR 11,590.00' or 'Net taxable value | 95,260.00'."""
    text = line.text
    match = _MONEY_AT_END.search(text)
    if match is None:
        # e.g. 'Page subtotal (excludes tax): INR 139,876.00. The final summary ...'
        match = re.search(r"(\(?-?\d[\d,]*\.\d{2}\)?)", text)
        if match is None:
            return
    label = text[:match.start()]
    kind = classify_summary_label(label)
    if kind is None:
        return
    amount = parse_money(match.group(1))
    if amount is None:
        return
    summary_lines.append(source.value(to_number(amount), line.bbox, text, kind=kind,
                                      label=label.strip(" :|").strip()))


def _collect_parties(blocks: list[Block], source: Source, parties: dict) -> None:
    """Party sections on one page.

    A heading such as 'SUPPLIER / BILLED FROM' opens a section for a role.
    The section covers the cells below it whose left edge is at or right of
    the heading's left edge (side-by-side boxes have one heading each), until
    another heading line or a table. Headings are tracked across blocks
    because on scans the heading often sits in its own block.
    Inline labels such as 'Manufacturer: X' anywhere create a party too.
    """
    headings: list[tuple[float, str | None]] = []     # (left x of heading, role)
    for block in blocks:
        if block.kind == "table":
            headings = []
            continue
        for line in block.lines:
            heading_cells = [cell for cell in line.cells if is_heading(cell.text)]
            if heading_cells:
                headings = sorted((cell.bbox[0], _role_for_heading(cell.text)) for cell in heading_cells)
            for cell in line.cells:
                if cell in heading_cells:
                    continue
                _read_party_cell(cell, _role_at(headings, cell.bbox[0]), source, parties)


def _role_at(headings, x: float, tolerance: float = 10.0) -> str | None:
    role = None
    for heading_x, heading_role in headings:
        if heading_x <= x + tolerance:
            role = heading_role
    return role


def _read_party_cell(cell: Cell, role: str | None, source: Source, parties: dict) -> None:
    text = cell.text.strip()
    pair = _label_value(text)
    if pair is not None:
        label, value = pair
        for inline_role, words in INLINE_PARTY_LABELS:
            if any(re.search(rf"\b{re.escape(w)}\b", label) for w in words):
                party = parties.setdefault(inline_role, _empty_party(inline_role))
                if party["name"] is None:
                    party["name"] = source.value(value, cell.bbox, text, origin=cell.origin)
    if role is None:
        return
    party = parties.setdefault(role, _empty_party(role))
    if pair is not None:
        label, value = pair
        if "gstin" in label or "gst no" in label or "gst number" in label:
            if party["gstin"] is None:
                compact = value.replace(" ", "")
                party["gstin"] = source.value(compact, cell.bbox, text, origin=cell.origin,
                                              format_valid=bool(GSTIN_FORMAT.match(compact)))
        elif label in NAME_LABELS or (label.endswith(" name") and "trade" not in label):
            if party["name"] is None:
                party["name"] = source.value(value, cell.bbox, text, origin=cell.origin)
        elif "trade name" in label:
            party.setdefault("trade_name", source.value(value, cell.bbox, text, origin=cell.origin))
    elif party["name"] is None and not party["_has_lines"]:
        # First plain line under the heading: the party's name.
        party["name"] = source.value(text, cell.bbox, text, origin=cell.origin)
    party["_has_lines"] = True


def _empty_party(role: str) -> dict:
    return {"role": role, "name": None, "gstin": None, "_has_lines": False}


def _invoice_fields(first_page_lines, labelled, parties, line_items, summary_lines) -> dict:
    invoice_number = None
    for label in ("invoice no", "invoice number", "invoice #", "bill no", "credit note no",
                  "debit note no", "document no", "document number"):
        for key, field in labelled.items():
            if key.startswith(label):
                invoice_number = field
                break
        if invoice_number:
            break
    if invoice_number is None:
        for line, source in first_page_lines[:6]:
            match = re.search(r"\binvoice\s+(?:no\.?\s*)?([A-Z0-9][A-Z0-9/-]*\d[A-Z0-9/-]*)\b",
                              line.text, re.IGNORECASE)
            if match:
                invoice_number = source.value(match.group(1), line.bbox, line.text)
                break

    invoice_date = None
    for key, field in labelled.items():
        if key in ("date", "invoice date", "doc date", "document date", "bill date", "dated"):
            parsed = parse_date(field["value"])
            if parsed:
                invoice_date = dict(field, value=parsed[0])
                break
    if invoice_date is None:
        for line, source in first_page_lines[:8]:
            parsed = parse_date(line.text)
            if parsed:
                invoice_date = source.value(parsed[0], line.bbox, line.text)
                break

    currency = None
    if "currency" in labelled:
        code = labelled["currency"]["value"].split()[0].upper()
        currency = dict(labelled["currency"], value=code)
    if currency is None:
        for line, source in first_page_lines:
            for code in CURRENCY_CODES:
                if re.search(rf"\b{code}\b", line.text):
                    currency = source.value(code, line.bbox, line.text)
                    break
            if currency is None:
                for symbol, code in CURRENCY_SYMBOLS.items():
                    if symbol in line.text:
                        currency = source.value(code, line.bbox, line.text)
                        break
            if currency:
                break

    seller = parties.get("seller")
    totals = [line for line in summary_lines if line["kind"] == "total"]
    return {
        "invoice_number": invoice_number,
        "date": invoice_date,
        "currency": currency,
        "vendor": seller["name"] if seller else None,
        "total": dict(totals[-1]) if totals else None,     # the last printed total
        "line_items": line_items,
    }


INVOICE_LIKE = ("invoice", "credit_note", "debit_note")

# Checked in this order against the title line first, then the first lines.
DOCUMENT_TYPE_WORDS = [
    ("credit_note", ["credit note"]),
    ("debit_note", ["debit note"]),
    ("notice", ["notice"]),
    ("registration_certificate", ["registration"]),
    ("agreement", ["agreement", "contract"]),
    ("register", ["register"]),
    ("invoice", ["invoice", "bill"]),
]


def _document_type(first_page_lines, line_items) -> str:
    title = first_page_lines[0][0].text.lower() if first_page_lines else ""
    heading = " ".join(line.text for line, _ in first_page_lines[:3]).lower()
    for text in (title, heading):
        for kind, words in DOCUMENT_TYPE_WORDS:
            if any(re.search(rf"\b{re.escape(word)}\b", text) for word in words):
                return kind
    return "invoice" if line_items else "other"


# ----------------------------------------------------------------- checks

TOLERANCE = Decimal("0.01")


def _dec(number) -> Decimal:
    return Decimal(str(number))


def _check_totals(line_items, summary_lines, pages, document_id) -> list[dict]:
    """Compare printed totals with the rows. Report, never correct."""
    warnings = []
    if not line_items:
        return warnings

    # 1. Page subtotals against the rows on that page.
    for line in summary_lines:
        if line["kind"] != "page_subtotal":
            continue
        page_rows = sum((_dec(i["amount"]) for i in line_items if i["page"] == line["page"]), Decimal(0))
        if abs(page_rows - _dec(line["value"])) > TOLERANCE:
            warnings.append(_mismatch("page_subtotal_mismatch", line, page_rows,
                                      f"Page {line['page']} subtotal"))

    rows_sum = sum((_dec(i["amount"]) for i in line_items), Decimal(0))
    subtotals = [s for s in summary_lines if s["kind"] == "subtotal"]
    totals = [s for s in summary_lines if s["kind"] == "total"]
    charges = [s for s in summary_lines if s["kind"] == "charge"]

    # 2. Subtotal against the rows.
    expected_base = rows_sum
    if subtotals:
        subtotal = subtotals[-1]
        if abs(rows_sum - _dec(subtotal["value"])) > TOLERANCE:
            warnings.append(_mismatch("subtotal_mismatch", subtotal, rows_sum, "Subtotal"))
        expected_base = _dec(subtotal["value"])

    # 3. Total against subtotal (or rows) plus printed charges such as tax.
    if totals:
        total = totals[-1]
        expected_total = expected_base + sum((_dec(c["value"]) for c in charges), Decimal(0))
        if abs(expected_total - _dec(total["value"])) > TOLERANCE:
            warning = _mismatch("total_mismatch", total, expected_total, "Printed total")
            warning["details"]["computed_from"] = (
                ("subtotal" if subtotals else "sum of rows")
                + (" + " + " + ".join(c["label"] for c in charges) if charges else ""))
            warning["details"]["rows_sum"] = to_number(rows_sum)
            warnings.append(warning)
    return warnings


def _mismatch(kind: str, printed_line: dict, computed: Decimal, what: str) -> dict:
    printed = _dec(printed_line["value"])
    difference = printed - computed
    return {
        "type": kind,
        "severity": "warning",
        "message": (f"{what} is printed as {printed:,.2f} but the extracted figures give "
                    f"{computed:,.2f} (difference {difference:,.2f}). Not corrected."),
        "document_id": printed_line["document_id"],
        "page": printed_line["page"],
        "bbox": printed_line["bbox"],
        "anchor": printed_line["anchor"],
        "details": {"printed": float(printed), "computed": float(computed),
                    "difference": float(difference)},
    }


def _check_row_arithmetic(line_items) -> list[dict]:
    warnings = []
    for item in line_items:
        if item["quantity"] is None or item["unit_price"] is None:
            continue
        expected = _dec(item["quantity"]) * _dec(item["unit_price"])
        if abs(expected - _dec(item["amount"])) > TOLERANCE:
            warnings.append({
                "type": "row_arithmetic_mismatch",
                "severity": "warning",
                "message": (f"Row '{item['description']}': {item['quantity']} x {item['unit_price']} = "
                            f"{expected:,.2f}, but the amount is printed as {item['amount']:,.2f}."),
                "document_id": item["document_id"], "page": item["page"], "bbox": item["bbox"],
                "anchor": item["anchor"],
                "details": {"computed": float(expected), "printed": item["amount"]},
            })
    return warnings
