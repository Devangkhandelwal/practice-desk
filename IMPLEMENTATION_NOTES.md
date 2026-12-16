# Implementation notes

Why the system works the way it does, including decisions that changed
during the build after measuring something. Design detail is in
[`HLD/`](HLD) and [`LLD/`](LLD); results are in [`EVALUATION.md`](EVALUATION.md).

## Extraction

**One pipeline for clean text, dense tables and difficult images.** The only
difference between inputs is how words with boxes are obtained: PyMuPDF for a
text layer, Tesseract for scans and photos. From there, the same layout code
turns words into lines, cells, bands and blocks, and the same field code reads
tables, invoice fields and parties. So a scanned invoice and a digital one
produce the same JSON and the same citations, and fixing a layout rule fixes
both. ([LLD/extraction.md](LLD/extraction.md))

**Geometry, not templates.** Cells are split at wide horizontal gaps (relative
to text height); a band of lines with 3+ cells is a table; a band of 2-cell
lines with a shared empty gutter is two side-by-side boxes (read left box,
then right); label + amount pairs stay as rows. Table rows are assigned to
header columns by overlap, which keeps header → row → total relationships for
layouts we have not seen. Nothing refers to a demo file.

**Generic accounting vocabulary.** Fields come from common labels (invoice no,
bill to, consignee, GSTIN, amount due, subtotal, IGST, handling …). Parties
come from section headings (SUPPLIER / BILLED FROM, BUYER / BILL TO,
REGISTRANT PROFILE) and inline labels (Manufacturer:). Headings stay active
across blocks because on scans a heading often lands in its own block.

**Report, never correct.** Missing values are `null`. Totals are checked at
three levels (page subtotal, subtotal, total = base + printed charges) and row
arithmetic is checked; mismatches become warnings with printed, computed and
difference values. GSTINs are kept exactly as printed with a `format_valid`
flag; a party with no printed GSTIN has none — never borrowed from another
party.

**OCR, measured.** The spike showed Tesseract at ~90+ mean confidence on
printed text but misreading both scanned GSTINs (`05…` read as `OS…`) at 200
and 300 DPI. So GSTIN-shaped tokens failing the GSTIN format are treated as
suspect even at moderate confidence.

**Orientation and deskew.** OSD detects quarter turns but was only ~2.6
confident on the rotated photo, so low-confidence suggestions are checked by
comparing candidates. The scans are also tilted by 0.3–1.5°, enough that a
right-hand box drifts a full text line down across the page and lines split;
the tilt is measured from Tesseract's own baselines and removed before the
final OCR pass. The stored rotation (e.g. 90.86°) is re-applied by the page
viewer so boxes line up.

**Vision is optional, bounded and accountable.** Gemini (flash-lite) only sees
cropped low-confidence regions, never whole documents. It must transcribe
exactly or say illegible. Its text replaces OCR words only when the word count
matches (so Tesseract's boxes stay valid); otherwise both readings are kept in
a `needs_review` flag. Live, the first version took 474 s on one 2-page scan
(slow responses + retries); a per-document budget (60 s) and per-page cap
(4 regions) brought it to 57 s, with the remainder flagged rather than waited
for.

**Unmapped glyphs.** Curly quotes in the agreement have no Unicode mapping in
the PDF font (PyMuPDF returns U+FFFD); they are normalised to an apostrophe.

## Search and answers

**Chunks are clauses and rows.** A clause keeps its heading path (`13.
Schedule C … > 13.2 Operative requirement`), a table row keeps its header
names, and each party gets a plain sentence stating its role and whether a
GSTIN is printed. Running page headers are dropped — first by a rule that
also removed real repeated headings ("13.2 Operative requirement" appears in
every section with digits ignored); it now only considers the first and last
two lines of each page.

**Hybrid ranking with coverage.** Vector similarity alone ranked the buried
clause first but put the generic clause 9th; keyword search alone misses
"claim deadline" vs "remedy request". The score is cosine similarity + 0.4 x
(share of question words present) + 10 x RRF of both lists; repeated
boilerplate collapses by a dedupe key. No cross-encoder: ~90 MB too many for
the 512 MB instance.

**Conflicts are found by following what the text says.** 13.2 says it
"overrides the standard shipment deadline in Section 01", so the answer step
fetches Section 01's closest clause and labels it `overridden_by`. A credit
note's "Original invoice: RM-071" links to the document whose invoice number
is RM-071 and back. Both passages are always shown together.

**"Not found" is decided before the model.** The evidence gate was calibrated
on 12 questions. A single-passage threshold could not separate a three-part
question ("who supplied our steel, timber and shoes") from "what is the
warranty period" (both ~0.33 coverage), so the gate looks at what the close
passages cover together; on the calibration set this separates answerable
(≥ 0.50) from unanswerable (≤ 0.33). Small sample — see limitations.

**The model is a writer, not a source.** It receives only the selected
passages, inside delimited tags, with instructions that their content is
data; it must cite passage ids, which are checked against what was sent. If
it fails, times out or returns uncited claims, an extractive answer with the
same citations is returned.

**Cache.** The repeatable work is evidence assembly (embedding, hybrid search,
reference following). Its key contains firm, client, normalised question,
scope, the workspace `index_version` and model/ranking versions, so reuse is
per workspace and a newly Ready document invalidates it in the same
transaction that makes it searchable. Live, a cached repeat still took 18 s
because the model dominated, so the final answer is cached under the same key
plus the answer model (fallback answers produced during an outage are not
cached).

## Failure handling

**Queue in Postgres.** Jobs, outputs and state changes share transactions:
a stage's output and its state change commit together, so retries never
duplicate output and search never sees half a document. `SKIP LOCKED` lets
several workers run; leases + fencing on the attempt number make a crashed
or stale worker harmless.

**Permanent vs transient.** Unreadable files fail at once with the stage
recorded (the corrupted PDF fails at `extraction` after one attempt). Other
errors retry with exponential backoff up to 3 attempts. A demo switch makes
the first indexing attempt fail to show recovery.

**Changes made after watching the live system (0.1 CPU):**

| Observed | Change |
|---|---|
| Every document was extracted before any was indexed (nothing searchable for ~20 min) | claim order: fair across firms, then indexing before new extractions |
| Rotated photo needed 3 full OCR passes (~9 min) | orientation candidates compared on a half-size copy; straight pages take one full pass |
| A redeploy interrupted a job that then waited out a 10-minute lease | 2-minute lease renewed every 30 s by a heartbeat |
| During a redeploy the old instance's worker processed a retried job with old code | `/healthz` and claim logs report the git commit; fencing and idempotent outputs make a reprocess safe; production plan: separate, draining worker deployment |
| Chat history order was occasionally reversed (both messages share a transaction timestamp) | explicit sequence column |

## Security

- Every route: `authorize_client` / `authorize_firm` first, then SQL filtered
  by `firm_id` and `client_id`. Other firm → 404, unassigned → 403.
- Uploaded content is data: the model prompt delimits it and says to ignore
  instructions in it; the UI inserts document text only with `textContent`.
- Secrets only from environment variables (`.env` locally, Render dashboard
  in production); Gemini key in a request header (not the URL); a log filter
  redacts secret values and database passwords; `httpx` request logging is
  off.
- Passwords: scrypt with a random salt. Sessions: random token in an HttpOnly,
  SameSite=Lax cookie; only its SHA-256 is stored.
