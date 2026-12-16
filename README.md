# Practice Desk

Document intelligence for accounting practices: a multi-tenant SaaS where firms
create client workspaces, upload invoices, scans and agreements, and ask
evidence-backed questions. Every answer cites the exact document and page.

> Status: **in progress** (48-hour take-home). The checklists at the bottom are
> kept up to date as each slice lands.

## Live demo

- URL: https://practice-desk-wtg4.onrender.com (health check: `/healthz`)
- The web UI is not built yet; the JSON API under `/api` is live.
- The demo runs on Render's free tier. **After 15 minutes without traffic the
  service sleeps; the first request then takes about 30–60 seconds to wake it
  (cold start).** Uploads queued while it slept are processed after it wakes:
  all jobs and files are stored in Postgres, not on the instance.

### Demo logins

Passwords are not in this repository; they are supplied in the private
submission form. All accounts share one demo password.

| Email | Firm | Role | Can open |
|---|---|---|---|
| `owner@ledgerline.demo` | Ledgerline Associates | owner | all three clients |
| `asha@ledgerline.demo` | Ledgerline Associates | accountant | Juniper Transit, Cedar Fulfilment |
| `ravi@ledgerline.demo` | Ledgerline Associates | accountant | Meridian Venue Works |
| `meera@ledgerline.demo` | Ledgerline Associates | accountant | nothing (the unassigned member) |
| `juniper.client@ledgerline.demo` | Ledgerline Associates | client user | Juniper Transit only (upload + chat) |
| `owner@northpeak.demo` | Northpeak Tax Partners | owner | OCR and Recovery Lab (a separate firm) |

## Running locally

Requirements: Python 3.11, Docker (for the local Postgres), Tesseract 5 with
the `eng` and `osd` language data.

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements-dev.txt   # Windows
# .venv/bin/python -m pip install -r requirements-dev.txt     # macOS / Linux
cp .env.example .env            # then fill in the values
docker compose up -d db         # local Postgres + pgvector on localhost:5433
.venv/Scripts/python -m scripts.seed --with-fixtures
.venv/Scripts/uvicorn app.main:app --reload
```

To run the app against the local database instead of Neon, set
`DATABASE_URL=postgresql://desk:desk@localhost:5433/desk` in `.env`.

## Running tests

```bash
docker compose up -d db
.venv/Scripts/python -m pytest -q
```

The tests use a **disposable, local-only test database**: the pgvector
container from `docker-compose.yml` on `localhost:5433`. Its `desk:desk`
login (the default in `tests/conftest.py`) is not a real credential and only
works against that local container. The tests drop and recreate its schema,
so never point `TEST_DATABASE_URL` at a real database.

## Tools and APIs used

- **Claude Code** (Anthropic) was used to help write this project.
- Python 3.11, FastAPI, psycopg 3, PostgreSQL with pgvector (Neon free tier).
- PyMuPDF (PDF text layer and rendering), Tesseract 5 via pytesseract (OCR).
- fastembed with `BAAI/bge-small-en-v1.5` (local embeddings, no API).
- Google Gemini API (`gemini-3.5-flash-lite`, free tier): optional vision
  fallback for low-confidence handwriting and answer generation. Switchable
  off with `LLM_ENABLED=false` / `VISION_ENABLED=false`.
- Render (free web service, Docker) for hosting.

## Checklist against the brief

### What to demonstrate

| # | Point | Status |
|---|---|---|
| 1 | Upload a text invoice and a scanned invoice; show rows, total, handwritten/ambiguous note | not done |
| 2 | Agreement question answered from a later clause with exact clause + page; one query correctly unanswered | not done |
| 3 | Upload while querying; new doc becomes searchable; duplicate upload gives no duplicate hit; bad file fails without disruption | partly: upload, dedup, failure isolation and retry work in the API (tests); search not built yet |
| 4 | Evaluation with ≥6 repeatable checks, a limitation, a repeat-query reuse check | not done |
| 5 | Two firms, ≥2 clients in one firm, steel question in Juniper vs Meridian, denial for unassigned member and other firm, one firm queries while another uploads | partly: tenancy and access denial (403/404) work, are tested, and were checked on the live URL; chat not built yet |

### Submit these items

| Deliverable | Status |
|---|---|
| Live demo link | partly: deployed on Render with the API and demo accounts; UI not built yet |
| Public GitHub repository | done: https://github.com/Devangkhandelwal/practice-desk |
| HLD/ folder | not done |
| LLD/ folder | not done |
| Evidence and evaluation (EVALUATION.md, IMPLEMENTATION_NOTES.md, tests) | partly: 23 automated tests for tenancy, upload and jobs |
