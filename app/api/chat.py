"""Chat: questions and evidence-backed answers inside one client workspace.

A chat session belongs to one user AND one firm AND one client. Opening
another client starts a new session; a session id from another workspace is
refused (404), so one client's chat context can never be reused in another.
Each answer is computed from that workspace's evidence only; earlier turns
are stored for display but are not sent to the model.
"""

import copy
import time
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from psycopg.types.json import Jsonb
from pydantic import BaseModel

from app.access import authorize_client
from app.config import settings
from app.db import connection
from app.search.answer import answer_question, gather_evidence
from app.search.cache import cache_key, current_index_version, evidence_cache
from app.security import current_user

router = APIRouter(prefix="/api/firms/{firm_id}/clients/{client_id}/chat", tags=["chat"])


class ChatBody(BaseModel):
    question: str
    session_id: UUID | None = None
    document_id: UUID | None = None   # None = all Ready documents in the workspace
    no_cache: bool = False            # force a fresh retrieval (shown as cache "bypass")


def _session(conn, session_id, user_id, firm_id, client_id):
    row = conn.execute(
        """
        SELECT id FROM chat_sessions
        WHERE id = %s AND user_id = %s AND firm_id = %s AND client_id = %s
        """,
        (session_id, user_id, firm_id, client_id),
    ).fetchone()
    if row is None:
        raise HTTPException(404, "Not found")
    return row["id"]


@router.post("")
def ask(firm_id: UUID, client_id: UUID, body: ChatBody, user=Depends(current_user)):
    question = body.question.strip()
    if not question:
        raise HTTPException(400, "Question is empty")
    if len(question) > 1000:
        raise HTTPException(400, "Question is too long (1000 characters at most)")

    with connection() as conn:
        authorize_client(conn, user["id"], firm_id, client_id, "chat")
        if body.session_id is not None:
            session_id = _session(conn, body.session_id, user["id"], firm_id, client_id)
        else:
            session_id = conn.execute(
                "INSERT INTO chat_sessions (user_id, firm_id, client_id) VALUES (%s, %s, %s) RETURNING id",
                (user["id"], firm_id, client_id),
            ).fetchone()["id"]
        if body.document_id is not None:
            owned = conn.execute(
                "SELECT 1 FROM documents WHERE id = %s AND firm_id = %s AND client_id = %s",
                (body.document_id, firm_id, client_id),
            ).fetchone()
            if owned is None:
                raise HTTPException(404, "Not found")
        conn.commit()

    # 1. Evidence (database work, possibly from the cache).
    started = time.monotonic()
    with connection() as conn:
        index_version = current_index_version(conn, firm_id, client_id)
        key = cache_key(firm_id, client_id, question, body.document_id, index_version)
        cached = None if body.no_cache else evidence_cache.get(key)
        if cached is not None:
            evidence, age = copy.deepcopy(cached[0]), cached[1]
            cache_info = {"status": "hit", "age_seconds": round(age, 1)}
        else:
            evidence = gather_evidence(conn, firm_id, client_id, question, body.document_id)
            evidence_cache.put(key, copy.deepcopy(evidence))
            cache_info = {"status": "bypass" if body.no_cache else "miss"}
        cache_info.update({"key": key[:12], "index_version": index_version})

    # 2. The answer (may call the model for several seconds): no database
    #    connection or transaction is held meanwhile. The final answer is
    #    cached under the same key plus the answer model, so a repeated
    #    question skips the model too; a new index_version still invalidates it.
    answer_key = f"answer:{key}:{settings.gemini_model if settings.llm_enabled else 'extractive'}"
    cached_answer = None if body.no_cache else evidence_cache.get(answer_key)
    if cached_answer is not None and cache_info["status"] == "hit":
        answer = copy.deepcopy(cached_answer[0])
        cache_info["answer_reused"] = True
    else:
        answer = answer_question(None, firm_id, client_id, question, document_id=body.document_id,
                                 evidence=evidence)
        if answer.get("mode") != "extractive" or not settings.llm_enabled:
            # Do not keep a fallback answer when the model was merely down.
            evidence_cache.put(answer_key, copy.deepcopy(answer))
        cache_info["answer_reused"] = False
    answer["cache"] = cache_info

    # 3. Record timing and history.
    with connection() as conn:
        conn.execute(
            "INSERT INTO query_timings (firm_id, cache, duration_ms) VALUES (%s, %s, %s)",
            (firm_id, cache_info["status"], int((time.monotonic() - started) * 1000)),
        )
        conn.execute("INSERT INTO chat_messages (session_id, role, content) VALUES (%s, 'user', %s)",
                     (session_id, Jsonb({"question": question,
                                         "document_id": str(body.document_id) if body.document_id else None})))
        conn.execute("INSERT INTO chat_messages (session_id, role, content) VALUES (%s, 'assistant', %s)",
                     (session_id, Jsonb(answer)))
    return {"session_id": str(session_id), **answer}


@router.get("/sessions/{session_id}")
def history(firm_id: UUID, client_id: UUID, session_id: UUID, user=Depends(current_user)):
    with connection() as conn:
        authorize_client(conn, user["id"], firm_id, client_id, "chat")
        _session(conn, session_id, user["id"], firm_id, client_id)
        rows = conn.execute(
            "SELECT role, content, created_at FROM chat_messages WHERE session_id = %s ORDER BY created_at, id",
            (session_id,),
        ).fetchall()
    return [{"role": r["role"], "content": r["content"], "created_at": r["created_at"].isoformat()} for r in rows]
