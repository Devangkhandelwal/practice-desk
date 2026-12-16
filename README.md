# Practice Desk

Document intelligence for accounting practices. Firms sign up as independent
tenants, create client workspaces, assign accountants, upload invoices, scans
and agreements, and ask questions that are answered **only from that
client's documents, with the exact page and box cited**.

- Live demo: **https://practice-desk-wtg4.onrender.com**
- Design: [`HLD/`](HLD) (architecture, scale, failure behaviour) ·
  [`LLD/`](LLD) (API contracts, data model, access checks, jobs, citations, sequence)
- Evidence: [`EVALUATION.md`](EVALUATION.md) (14 repeatable checks + live run) ·
  [`IMPLEMENTATION_NOTES.md`](IMPLEMENTATION_NOTES.md) (decisions)

> **Cold start:** the demo runs on Render's free tier. After 15 minutes
> without traffic the service sleeps; the first request then takes about
> 30–60 seconds while it wakes up. The free instance has 0.1 CPU, so OCR of a
> scanned page takes minutes there (seconds on a normal CPU). Queued uploads
> survive sleep and restarts: files and jobs live in Postgres.

## What it does

| Area | Behaviour |
|---|---|
| Tenancy | Signup creates a new one-person firm (never joins another). Owners/admins create client workspaces, add members (one-time password) and assign accountants. Client users see only their own workspace. Another firm's data → 404; an unassigned member → 403. One access check (`app/access.py`) runs on every route, and every query filters by firm **and** client. |
| Upload | PDF, PNG, JPEG; batches; type checked by content; returns a document id at once (`202`). Status Queued → Processing → Ready / Failed (with the failed stage: extraction or indexing). Same bytes in a workspace = the same document; same name with different bytes = a new one. |
| Processing | Postgres job queue (`SKIP LOCKED`), per-firm concurrency cap with fair ordering, 2-minute leases renewed by a heartbeat, fencing, bounded retries with backoff, idempotent outputs, a demo switch that simulates a transient failure. |
| Extraction | Page-by-page transcription in reading order; tables with header → row relationships; invoice fields (vendor, number, date, currency, line items with description / quantity / unit price / amount, total); seller, bill-to, ship-to, manufacturer and GST registrant kept apart; GSTINs exactly as printed with a format check. Totals that do not match the rows are reported, never corrected. Scans and photos: Tesseract with orientation detection and deskew; low-confidence regions are re-read by an optional vision model or flagged for review — never guessed. Everything points back to document, page and box. |
| Search & chat | Clause- and row-level chunks with their section; hybrid full-text + vector search over Ready documents in the current workspace; cross-references followed (a clause that overrides another, a credit note and its original invoice) so conflicts are shown together; "Not found in the indexed documents" when the evidence is not there; citations open the original page with the box highlighted; one document or the whole workspace. |
| Reuse | Assembled evidence (and the answer) cached per firm + client + question + scope + workspace index version + model versions; every reply says `cache: hit` or `miss`; a document becoming Ready invalidates it. |
| Operations | `/api/metrics`: queue depth, oldest waiting job, retries, per-stage and query latency, cache hit ratio. `/healthz` shows the deployed commit. |

## Demo logins

Passwords are **not** in this repository; they are in the private submission
form. All demo accounts share one password.

| Email | Firm | Role | Can open |
|---|---|---|---|
| `owner@ledgerline.demo` | Ledgerline Associates | owner | all three clients, firm settings |
| `asha@ledgerline.demo` | Ledgerline Associates | accountant | Juniper Transit, Cedar Fulfilment |
| `ravi@ledgerline.demo` | Ledgerline Associates | accountant | Meridian Venue Works |
| `meera@ledgerline.demo` | Ledgerline Associates | accountant | nothing (the unassigned member) |
| `juniper.client@ledgerline.demo` | Ledgerline Associates | client user | Juniper Transit only (upload + chat) |
| `owner@northpeak.demo` | Northpeak Tax Partners | owner | OCR and Recovery Lab (a separate firm) |

The demo fixtures are already uploaded to their workspaces. Try:
*Cedar Fulfilment* → "What is the claim deadline for a delayed
temperature-controlled shipment?"; *Meridian Venue Works* → "Who supplied our
steel, who manufactured it, and what GSTIN belongs to the manufacturer?";
*Juniper Transit* → Inspect the timber scan → Warnings & flags.

## Input limits

| Limit | Value |
|---|---|
| File types | PDF, PNG, JPEG (checked by file content, not extension) |
| File size | 20 MB |
| PDF pages | 60 per file |
| Image size | 40 megapixels |
| PDFs per client workspace | 50 |
| Files per upload | 20 |

Rejected with a clear message: unsupported type (415), too large (413),
workspace full (409). A file that looks like a PDF but cannot be read fails at
the `extraction` stage without affecting other files.

## Running locally

Requirements: Python 3.11, Docker (local Postgres with pgvector), Tesseract 5
with `eng` and `osd` data (Windows: `winget install UB-Mannheim.TesseractOCR`;
Debian/Ubuntu: `apt install tesseract-ocr tesseract-ocr-osd`).

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements-dev.txt     # Windows
# .venv/bin/python -m pip install -r requirements-dev.txt       # macOS / Linux
cp .env.example .env          # fill in values; GEMINI_API_KEY is optional
docker compose up -d db       # Postgres + pgvector on localhost:5433
```

Set `DATABASE_URL=postgresql://desk:desk@localhost:5433/desk_dev` in `.env`
for a local database (create it once:
`docker compose exec db psql -U desk -c "CREATE DATABASE desk_dev"`), then:

```bash
DEMO_PASSWORD=choose-one .venv/Scripts/python -m scripts.seed --with-fixtures
.venv/Scripts/uvicorn app.main:app --port 8010      # open http://localhost:8010
```

On Windows, if Tesseract is not on `PATH`, set
`TESSERACT_CMD=C:\Program Files\Tesseract-OCR\tesseract.exe`. Docker image:
`docker build -t practice-desk .` (same Tesseract and model as production).

Admin tool: `python -m scripts.reprocess --missing-chunks | --all` re-runs the
pipeline after an upgrade.

## Running tests

```bash
docker compose up -d db
.venv/Scripts/python -m pytest -q          # 64 tests, ~4.5 minutes (OCR + embeddings)
.venv/Scripts/python -m scripts.run_eval   # 14 end-to-end checks -> EVALUATION.md
```

The tests use a **disposable, local-only test database**: the pgvector
container from `docker-compose.yml` on `localhost:5433`. Its `desk:desk` login
(the default in `tests/conftest.py`) is not a real credential and only works
against that local container. The tests drop and recreate its schema, so
never point `TEST_DATABASE_URL` at a real database. The model and vision are
switched off in tests so results are repeatable and offline.

Live checks: `DEMO_PASSWORD=… python -m scripts.live_demo <url>` runs the
brief's demonstration against a deployment.

## Deployment

One Docker image (API + background worker thread + static UI) on Render's free
web service, defined in [`render.yaml`](render.yaml); Postgres on Neon (free)
with pgvector. Secrets (`DATABASE_URL`, `SESSION_SECRET`, `GEMINI_API_KEY`) are
set in the Render dashboard, never in the repository; see
[`.env.example`](.env.example). Pushing to `main` redeploys.

## Tools and APIs used

- **Claude Code** (Anthropic) was used to help write this project.
- Python 3.11, FastAPI, Uvicorn, psycopg 3, Jinja-free static UI (vanilla JS).
- PostgreSQL with **pgvector** (Neon free tier) — data, queue, vectors, full-text search.
- **PyMuPDF** — PDF text layer, word boxes, page rendering.
- **Tesseract 5** via pytesseract — OCR, orientation detection.
- **fastembed** with `BAAI/bge-small-en-v1.5` — local embeddings, no API.
- **Google Gemini API** (`gemini-3.5-flash-lite`, free tier) — optional
  vision re-read of low-confidence crops, and answer wording over the
  selected passages. Off switches: `VISION_ENABLED=false`, `LLM_ENABLED=false`.
- **Render** (free web service, Docker) and **Neon** (free Postgres) for hosting.
- GitHub for the repository.

## Known limitations

- **Free-tier speed:** 0.1 CPU makes scanned pages slow (minutes) and the
  service sleeps when idle. One worker thread processes one job at a time.
- **Evidence gate calibrated on 12 questions.** It separates the demo's
  answerable and unanswerable questions, but a larger labelled set is needed
  before trusting it on other document types (see EVALUATION.md, "next").
- **Handwriting:** read only by the optional vision model; without it,
  handwritten regions are flagged for review. Handwriting written over printed
  text is read partially (the crop follows the printed line).
- **Layout heuristics:** tables need visible column gaps; borderless tables
  with very tight columns, or rotated tables inside a page, can merge cells.
- **Cache is per process** (fine for one instance; Redis with the same key for several).
- **Chat is single-turn:** earlier turns are shown but not sent to the model.
- **Invites** create an account with a one-time password shown once; there is no email delivery.

## Checklist against the brief

### What to demonstrate

| # | Point | Status |
|---|---|---|
| 1 | Upload a text invoice and a scanned invoice; rows, reported total, handwritten / ambiguous note | done — EVALUATION.md L1, checks 1–2 |
| 2 | Agreement question answered from a later clause with exact clause + page; one query correctly unanswered | done — L3, L5, checks 6–7 |
| 3 | Upload while querying; new document becomes searchable; duplicate gives no duplicate hit; bad file fails without disruption | done — L2, L6–L8, L13 (first answer used the fallback) |
| 4 | Evaluation with ≥ 6 repeatable checks, a limitation, a reuse check and how stale results are avoided | done — 14 automated + 13 live checks |
| 5 | Two firms, ≥ 2 clients in one firm; steel question in Juniper vs Meridian; denial for unassigned member and other firm; one firm queries while another uploads | done — L9–L12, check 14 |

### Submit these items

| Deliverable | Status |
|---|---|
| Live demo link | done — https://practice-desk-wtg4.onrender.com |
| Public GitHub repository | done — https://github.com/Devangkhandelwal/practice-desk |
| HLD/ folder | done |
| LLD/ folder | done |
| Evidence and evaluation (EVALUATION.md, IMPLEMENTATION_NOTES.md, tests) | done |
