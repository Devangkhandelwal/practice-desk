"""Hybrid retrieval over one client workspace.

1. Scope (in SQL, every time): chunks of this firm AND this client, whose
   document is Ready, optionally one document only.
2. Two candidate lists from Postgres:
     - keyword: full-text search (tsvector, OR of the query's content words)
     - vector:  cosine distance to the query embedding (pgvector)
3. Fusion and rerank, in Python, on the union of both lists:
     score = cosine similarity
           + 0.4 * coverage   (share of the query's content words in the chunk)
           + 10  * RRF        (reciprocal-rank fusion of the two rank lists)
   Coverage rewards the specific clause that contains the asked-about words
   ("delayed", "temperature-controlled", "deadline") over a generic clause
   that only matches the topic.
4. Near-identical chunks (same dedupe_key: repeated boilerplate, or the same
   row) are collapsed to the best one.

No cross-encoder reranker: it would add ~90 MB of model to a 512 MB instance.
"""

import re

from app.pipeline.embed import embed_query

CANDIDATES_PER_LIST = 40
RRF_K = 60

STOPWORDS = set("""
a an and are as at be by did do does for from has have how i in is it its of on or our s
the their this to was we what when where which who whom whose why with you your can should
would could there that these those any all about into than then them they me my not no
""".split())


def content_terms(text: str) -> list[str]:
    words = re.findall(r"[a-z0-9]+", text.lower())
    return [w for w in words if w not in STOPWORDS and len(w) > 1]


def _stem(word: str) -> str:
    """A deliberately crude stemmer for coverage: shipments -> shipment."""
    for suffix in ("ing", "ed", "es", "s"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 4:
            return word[: -len(suffix)]
    return word


def _key(word: str) -> str:
    """Stem, then keep at most 6 characters: supplied/supplier -> 'suppli'."""
    return _stem(word)[:6]


def coverage(query_terms: list[str], text: str) -> float:
    """Share of the question's content words that appear in the text. A word
    counts as present if some word in the text starts with its key, so
    'supplied' matches 'supplier' and 'steel' matches 'Steelworks'."""
    if not query_terms:
        return 0.0
    chunk_words = set(re.findall(r"[a-z0-9]+", text.lower()))
    wanted = {_key(t) for t in query_terms}
    present = sum(1 for key in wanted if any(word.startswith(key) for word in chunk_words))
    return present / len(wanted)


def search(conn, firm_id, client_id, query: str, document_id=None, limit: int = 8,
           query_vector: list[float] | None = None) -> list[dict]:
    terms = content_terms(query)
    if query_vector is None:
        query_vector = embed_query(query)
    tsquery = " | ".join(sorted(set(terms))) if terms else None

    rows = conn.execute(
        """
        WITH scope AS (
            SELECT c.id, c.embedding, c.tsv
            FROM chunks c
            JOIN documents d ON d.id = c.document_id
            WHERE c.firm_id = %(firm_id)s
              AND c.client_id = %(client_id)s
              AND d.firm_id = %(firm_id)s
              AND d.client_id = %(client_id)s
              AND d.status = 'ready'
              AND (%(document_id)s::uuid IS NULL OR c.document_id = %(document_id)s::uuid)
        ),
        by_vector AS (
            SELECT id, row_number() OVER (ORDER BY embedding <=> %(vector)s::vector) AS rank
            FROM scope
            ORDER BY embedding <=> %(vector)s::vector
            LIMIT %(n)s
        ),
        by_keyword AS (
            SELECT id, row_number() OVER (ORDER BY ts_rank_cd(tsv, query) DESC) AS rank
            FROM scope, to_tsquery('english', coalesce(%(tsquery)s, '')) AS query
            WHERE %(tsquery)s IS NOT NULL AND tsv @@ query
            ORDER BY ts_rank_cd(tsv, query) DESC
            LIMIT %(n)s
        )
        SELECT c.id, c.document_id, c.page_no, c.ord, c.kind, c.section, c.text, c.bbox,
               c.dedupe_key, d.filename,
               1 - (c.embedding <=> %(vector)s::vector) AS similarity,
               v.rank AS vector_rank, k.rank AS keyword_rank
        FROM chunks c
        JOIN documents d ON d.id = c.document_id
        LEFT JOIN by_vector v ON v.id = c.id
        LEFT JOIN by_keyword k ON k.id = c.id
        WHERE (v.id IS NOT NULL OR k.id IS NOT NULL)
          AND c.firm_id = %(firm_id)s AND c.client_id = %(client_id)s
        """,
        {"firm_id": firm_id, "client_id": client_id, "document_id": document_id,
         "vector": query_vector, "tsquery": tsquery, "n": CANDIDATES_PER_LIST},
    ).fetchall()

    scored = []
    for row in rows:
        rrf = 0.0
        if row["vector_rank"] is not None:
            rrf += 1.0 / (RRF_K + row["vector_rank"])
        if row["keyword_rank"] is not None:
            rrf += 1.0 / (RRF_K + row["keyword_rank"])
        cover = coverage(terms, (row["section"] or "") + " " + row["text"])
        score = float(row["similarity"]) + 0.4 * cover + 10 * rrf
        scored.append({
            "chunk_id": str(row["id"]),
            "document_id": str(row["document_id"]),
            "filename": row["filename"],
            "page": row["page_no"],
            "kind": row["kind"],
            "section": row["section"],
            "text": row["text"],
            "bbox": list(row["bbox"]) if row["bbox"] else None,
            "dedupe_key": row["dedupe_key"],
            "scores": {"final": round(score, 4), "similarity": round(float(row["similarity"]), 4),
                       "coverage": round(cover, 3), "rrf": round(rrf, 5),
                       "vector_rank": row["vector_rank"], "keyword_rank": row["keyword_rank"]},
        })

    scored.sort(key=lambda hit: hit["scores"]["final"], reverse=True)
    results, seen = [], set()
    for hit in scored:
        if hit["dedupe_key"] in seen:
            continue
        seen.add(hit["dedupe_key"])
        results.append(hit)
        if len(results) == limit:
            break
    return results
