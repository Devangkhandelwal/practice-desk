"""Reuse of assembled evidence for repeated questions.

What is reused
--------------
The expensive, repeatable part of answering: embedding the question, the
hybrid search, and following cross-references. The answer itself is still
produced per request from that evidence.

Key (all parts must match for a hit)
------------------------------------
    firm_id + client_id          -> reuse never crosses a firm or a workspace
    normalised question          -> case / spacing / trailing punctuation ignored
    scope                        -> one document id, or "all" Ready documents
    index_version                -> per workspace, bumped in the same transaction
                                    that makes a document Ready, so a new or
                                    re-indexed document invalidates every entry
    embedding model version      -> a model change invalidates
    RETRIEVAL_VERSION            -> a change to ranking/gating code invalidates

Limits: at most MAX_ENTRIES entries (least recently used evicted) and each
entry lives TTL_SECONDS. The cache is per process (lost on restart, which is
safe: it only holds derived data). With several instances, the same key
would move to Redis or Postgres unchanged.
"""

import hashlib
import re
import threading
import time
from collections import OrderedDict

from app.pipeline.embed import EMBEDDING_MODEL_VERSION

RETRIEVAL_VERSION = "r1"
MAX_ENTRIES = 256
TTL_SECONDS = 600


def normalise_question(text: str) -> str:
    text = re.sub(r"\s+", " ", text.strip().lower())
    return text.rstrip("?.! ")


def cache_key(firm_id, client_id, question: str, document_id, index_version: int) -> str:
    parts = [str(firm_id), str(client_id), normalise_question(question), str(document_id or "all"),
             f"index:{index_version}", EMBEDDING_MODEL_VERSION, RETRIEVAL_VERSION]
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()


class TtlLruCache:
    def __init__(self, max_entries: int = MAX_ENTRIES, ttl_seconds: float = TTL_SECONDS, clock=time.monotonic):
        self.max_entries = max_entries
        self.ttl_seconds = ttl_seconds
        self.clock = clock
        self._entries: OrderedDict[str, tuple[float, object]] = OrderedDict()
        self._lock = threading.Lock()
        self.hits = 0
        self.misses = 0

    def get(self, key: str):
        """Return (value, age_seconds) or None."""
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                self.misses += 1
                return None
            stored_at, value = entry
            age = self.clock() - stored_at
            if age > self.ttl_seconds:
                del self._entries[key]
                self.misses += 1
                return None
            self._entries.move_to_end(key)       # most recently used
            self.hits += 1
            return value, age

    def put(self, key: str, value) -> None:
        with self._lock:
            self._entries[key] = (self.clock(), value)
            self._entries.move_to_end(key)
            while len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)  # least recently used

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self.hits = self.misses = 0

    def __len__(self) -> int:
        return len(self._entries)


evidence_cache = TtlLruCache()


def current_index_version(conn, firm_id, client_id) -> int:
    row = conn.execute("SELECT index_version FROM clients WHERE id = %s AND firm_id = %s",
                       (client_id, firm_id)).fetchone()
    return row["index_version"] if row else -1
