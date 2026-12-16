"""Local text embeddings (no external API).

Model: BAAI/bge-small-en-v1.5 through fastembed (quantized ONNX, 384
dimensions, ~67 MB). Loaded lazily, once per process, with one ONNX thread
to keep memory and CPU predictable on a 512 MB instance.

EMBEDDING_MODEL_VERSION is part of every search-cache key: changing the
model invalidates cached query vectors and assembled contexts.
"""

import os
import threading

from fastembed import TextEmbedding

MODEL_NAME = "BAAI/bge-small-en-v1.5"
EMBEDDING_MODEL_VERSION = "bge-small-en-v1.5@fastembed"
DIMENSIONS = 384

# bge models retrieve better when the query (not the passage) gets this prefix.
QUERY_PREFIX = "Represent this sentence for searching relevant passages: "

_model: TextEmbedding | None = None
_lock = threading.Lock()


def _get_model() -> TextEmbedding:
    global _model
    with _lock:
        if _model is None:
            _model = TextEmbedding(
                model_name=MODEL_NAME,
                cache_dir=os.environ.get("FASTEMBED_CACHE_PATH"),
                threads=1,
            )
    return _model


def embed_passages(texts: list[str], batch_size: int = 16) -> list[list[float]]:
    model = _get_model()
    return [vector.tolist() for vector in model.embed(texts, batch_size=batch_size)]


def embed_query(text: str) -> list[float]:
    model = _get_model()
    vector = next(iter(model.embed([QUERY_PREFIX + text])))
    return vector.tolist()
