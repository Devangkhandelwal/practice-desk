# Practice Desk — Low-Level Design

| Document | Contents |
|---|---|
| [api.md](api.md) | API contracts: every route, request, response, status codes |
| [data-model.md](data-model.md) | ER diagram and table notes |
| [access-control.md](access-control.md) | The single access check, rules, where it is called, tests |
| [jobs.md](jobs.md) | Job state machine, claiming, leases and heartbeat, retries, deduplication, idempotency |
| [extraction.md](extraction.md) | Page model, layout, tables, fields, OCR and vision, output contract |
| [search-and-answers.md](search-and-answers.md) | Chunking, hybrid ranking, cross-references, evidence gate, prompt, cache |
| [citations.md](citations.md) | Coordinate systems and how a citation maps back to a highlighted page |
| [sequence.md](sequence.md) | Upload-to-search sequence diagram |

Code map:

```
app/
  main.py               app, routes for pages, /healthz
  config.py             settings from environment (secrets only read here)
  access.py             authorize_firm / authorize_client  <- the access check
  security.py           password hashing (scrypt), server-side sessions
  uploads.py            upload validation, dedup, document + job creation
  api/                  auth, firms, documents, search, chat, metrics routes
  worker/queue.py       claim / heartbeat / advance / fail (SQL)
  worker/runner.py      worker loop, heartbeat thread, stage dispatch
  pipeline/extract.py   extraction entry point (text layer vs OCR)
  pipeline/layout.py    words -> lines -> cells -> bands -> blocks
  pipeline/fields.py    tables, invoice fields, parties, totals checks
  pipeline/ocr.py       Tesseract, orientation, deskew, low-confidence regions
  pipeline/vision.py    optional Gemini re-read of a cropped region
  pipeline/chunking.py  clause / row / party chunks
  pipeline/embed.py     local embeddings (fastembed bge-small)
  pipeline/stages.py    compute + save for extraction and indexing
  search/retrieve.py    hybrid search
  search/answer.py      evidence gathering, gate, answer (model or extractive)
  search/cache.py       TTL + LRU cache and key
  pages_render.py       page image with highlight
  gemini.py             minimal Gemini REST client
migrations/             SQL, applied in order at startup
```
