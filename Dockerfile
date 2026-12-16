# One image: API + in-process worker + (later) server-rendered UI.
FROM python:3.11-slim

# Tesseract with English and orientation/script detection (osd) data,
# the same engine used in local development.
RUN apt-get update \
    && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-eng tesseract-ocr-osd \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    FASTEMBED_CACHE_PATH=/opt/models \
    TESSERACT_CMD=tesseract \
    OMP_NUM_THREADS=1 \
    MALLOC_ARENA_MAX=2

WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Run as an unprivileged user, who also owns the model cache.
RUN useradd --create-home appuser && mkdir -p /opt/models && chown appuser /opt/models
USER appuser

# Download the embedding model at build time, so a cold start on Render
# does not wait for (or depend on) a model download.
RUN python -c "from fastembed import TextEmbedding; TextEmbedding('BAAI/bge-small-en-v1.5', cache_dir='/opt/models')"

COPY app ./app
COPY migrations ./migrations
COPY scripts ./scripts

# Render sets $PORT. One uvicorn process: the worker thread lives inside it.
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --proxy-headers --forwarded-allow-ips='*'"]
