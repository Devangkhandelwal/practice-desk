# Extraction

Entry point: `extract_document(bytes, mime_type, document_id, ocr)` in
[`app/pipeline/extract.py`](../app/pipeline/extract.py) →
`{"pages": [...], "extraction": {...}}` (contract in [api.md](api.md)).

## One pipeline, three kinds of input

```mermaid
flowchart LR
    PDFpage["PDF page with a text layer<br/>(>= 25 characters)"] --> W1["PyMuPDF words<br/>exact boxes, origin=text"]
    Scan["PDF page without text<br/>(rendered at 200 DPI)"] --> OCR
    Image["PNG / JPEG<br/>(EXIF orientation applied)"] --> OCR
    OCR["Tesseract:<br/>1. OSD quarter turn<br/>2. full OCR<br/>3. deskew + re-OCR if tilted"] --> W2["words + confidence<br/>origin=ocr"]
    W2 --> LC{"low confidence or<br/>GSTIN-shaped but invalid?"}
    LC -- "no" --> L
    LC -- "yes, vision on, budget left" --> V["crop -> vision model<br/>(transcribe exactly or say illegible)"]
    LC -- "yes, otherwise" --> F["review flag<br/>needs_review = true"]
    V -- "legible, same word count" --> W3["words replaced token by token<br/>origin=vision; flag keeps both readings"]
    V -- "illegible / error / different count" --> F
    W1 --> L["layout: lines -> cells -> bands -> blocks"]
    W3 --> L
    F --> L
    L --> S["fields.py: tables, invoice fields,<br/>parties, references, totals checks"]
```

Clean text, dense tables and difficult images differ only in **how words are
obtained**. Everything after that (layout, tables, fields, checks, chunking)
is the same code, so a scanned invoice and a digital one produce the same
JSON shape and the same citations.

## Layout (`layout.py`)

| Step | Rule |
|---|---|
| line | words whose vertical centres are within half a text height |
| cell | split a line where the horizontal gap > max(1.2 x text height, 8 pt) |
| band | consecutive lines; new band at a vertical gap > 1.8 x height (3 x between table rows) or a change of shape (1 cell / 2 cells / 3+ cells per line) |
| block | `table` = 2+ lines of 3+ cells, or label + amount pairs; `columns` = 2-cell band with a shared empty gutter (side-by-side boxes; read left box fully, then right); `text` = the rest |
| transcription | blocks in order; tables as `cell | cell` rows (column order kept) |

## Tables and line items (`fields.py`)

- Header = first line with at most one amount-looking cell. Data cells are
  assigned to the header column they overlap most (else the nearest centre),
  so header → row relationships survive uneven spacing.
- A table without a header on a later page reuses the previous header if the
  column count matches (continuation pages).
- Column roles by header words: description (description, item, goods, …),
  quantity (qty, quantity), unit price (rate, unit price, price), amount
  (amount, taxable, total, value — the rightmost wins).
- A row becomes a **line item** if the table has description + amount
  columns and the row has an amount. `"45 KG"` → quantity 45, unit KG.

## Fields, parties, references

- Labels `label: value` are collected per cell (first occurrence wins).
- invoice number: `invoice no / bill no / credit note no / document no`, else
  `Invoice <id>` in the title lines. Date: labelled date, else the first date
  in the title lines; formats `02 Dec 2026`, `Dec 2, 2026`, ISO,
  `dd/mm/yyyy` (Indian convention). Currency: `Currency:` label, else an ISO
  code or symbol in the title lines.
- Parties: an upper-case heading (`SUPPLIER / BILLED FROM`, `BILL TO`,
  `CONSIGNEE / SHIP TO`, `REGISTRANT PROFILE`) opens a section for a role;
  cells at or right of the heading's left edge belong to it until the next
  heading line or a table (headings span blocks, because on scans they sit in
  their own block). Inline labels (`Manufacturer: X`) create a party anywhere.
  Name = `Legal name / Name` label, else the first plain line.
- GSTIN: copied **as printed** (spaces removed) with `format_valid` against
  `^\d{2}[A-Z]{5}\d{4}[A-Z][A-Z0-9]Z[A-Z0-9]$`. Never corrected, never
  copied between parties. A party without a printed GSTIN has `gstin: null`.
- References: `original invoice / against invoice / reference invoice` labels.
- Document type from the title line (credit note, notice, registration,
  agreement, register, invoice). Non-invoices get every invoice field `null`.

## Totals checks (warnings, never corrections)

1. Page subtotal vs the rows on that page.
2. Subtotal (`subtotal / net taxable / taxable value`) vs the sum of rows.
3. Total (`amount due / grand total / printed total / …`) vs subtotal (or rows)
   + charges printed between them (`IGST / CGST / tax / handling / freight / …`).
4. Each row: quantity x unit price vs amount.

Tolerance 0.01. The warning carries printed, computed, difference, page, box
and the source line.

## OCR details (`ocr.py`)

| Step | Detail |
|---|---|
| orientation | OSD; if it suggests a turn with confidence < 5, compare the candidates by (mean confidence x word count) on a half-size copy |
| deskew | median baseline slope of Tesseract lines with 4+ confident words spanning 150+ px; rotate if ≥ 0.15°, then OCR again |
| regions | each Tesseract line with a word < 60 confidence (punctuation-only tokens ignored), or a GSTIN-shaped token failing the format; GSTIN regions first |
| vision | at most 4 regions per page, 60 s per document; prompt says the image is data, transcribe exactly, `[?]` for unclear characters; replacement only when the word counts match |
| coordinates | pixels x (72 / DPI) → PDF points for scanned PDF pages; pixels for images; `pages.rotation` = quarter turn + deskew angle |

## Limits

20 MB per file, 60 pages per PDF, 40 megapixels per image, 50 PDFs per
workspace, 20 files per upload. Wrong type (by magic bytes) → 415, too large
→ 413, at upload. A file that looks valid but cannot be parsed → `Failed` at
`extraction`.
