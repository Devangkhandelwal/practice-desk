"""Search API: ranked evidence from Ready documents in one workspace."""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app.access import authorize_client
from app.db import connection
from app.search.retrieve import search
from app.security import current_user

router = APIRouter(prefix="/api/firms/{firm_id}/clients/{client_id}", tags=["search"])


class SearchBody(BaseModel):
    query: str
    document_id: UUID | None = None    # None = all Ready documents in the workspace
    limit: int = 8


def citation_url(firm_id, client_id, hit: dict) -> str:
    """Where the UI opens the original page with this chunk highlighted."""
    return (f"/api/firms/{firm_id}/clients/{client_id}/documents/{hit['document_id']}"
            f"/pages/{hit['page']}?highlight={hit['chunk_id']}")


@router.post("/search")
def search_workspace(firm_id: UUID, client_id: UUID, body: SearchBody, user=Depends(current_user)):
    query = body.query.strip()
    if not query:
        raise HTTPException(400, "Query is empty")
    with connection() as conn:
        authorize_client(conn, user["id"], firm_id, client_id, "view")
        if body.document_id is not None:
            owned = conn.execute(
                "SELECT 1 FROM documents WHERE id = %s AND firm_id = %s AND client_id = %s",
                (body.document_id, firm_id, client_id),
            ).fetchone()
            if owned is None:
                raise HTTPException(404, "Not found")
        hits = search(conn, firm_id, client_id, query, document_id=body.document_id,
                      limit=max(1, min(body.limit, 20)))
    for hit in hits:
        hit["citation_url"] = citation_url(firm_id, client_id, hit)
    return {"query": query, "results": hits}
