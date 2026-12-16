"""All runtime settings, read once from environment variables.

Secrets (DATABASE_URL, SESSION_SECRET, GEMINI_API_KEY) are only ever read
here and are never logged. See .env.example for the full list.
"""

import os
from dataclasses import dataclass

from dotenv import load_dotenv

# Load .env for local development. On Render the variables are set in the
# dashboard and there is no .env file, so this does nothing there.
load_dotenv()


def _bool(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None or value == "":
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def _int(name: str, default: int) -> int:
    value = os.environ.get(name)
    if value is None or value == "":
        return default
    return int(value)


@dataclass(frozen=True)
class Settings:
    database_url: str
    session_secret: str
    gemini_api_key: str
    llm_enabled: bool
    vision_enabled: bool
    gemini_model: str
    gemini_timeout_seconds: int
    vision_budget_seconds: float   # total vision time allowed per document

    # Input limits (documented in the README).
    max_file_bytes: int
    max_pdf_pages: int
    max_pdfs_per_workspace: int
    max_files_per_batch: int
    max_image_pixels: int

    # Worker.
    run_worker: bool               # start the in-process worker thread
    worker_poll_seconds: float
    firm_concurrency_cap: int      # running jobs allowed per firm at once
    job_lease_seconds: int
    heartbeat_seconds: int         # lease is extended this often while a job runs
    retry_base_seconds: int        # backoff = base * 2^(attempt-1)

    # OCR.
    tesseract_cmd: str
    ocr_dpi: int
    preview_dpi: int

    session_days: int
    cookie_secure: bool


def load_settings() -> Settings:
    return Settings(
        database_url=os.environ.get("DATABASE_URL", ""),
        session_secret=os.environ.get("SESSION_SECRET", ""),
        gemini_api_key=os.environ.get("GEMINI_API_KEY", ""),
        llm_enabled=_bool("LLM_ENABLED", True),
        vision_enabled=_bool("VISION_ENABLED", True),
        gemini_model=os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite"),
        gemini_timeout_seconds=_int("GEMINI_TIMEOUT_SECONDS", 15),
        vision_budget_seconds=float(os.environ.get("VISION_BUDGET_SECONDS", "60")),
        max_file_bytes=_int("MAX_FILE_BYTES", 20 * 1024 * 1024),
        max_pdf_pages=_int("MAX_PDF_PAGES", 60),
        max_pdfs_per_workspace=_int("MAX_PDFS_PER_WORKSPACE", 50),
        max_files_per_batch=_int("MAX_FILES_PER_BATCH", 20),
        max_image_pixels=_int("MAX_IMAGE_PIXELS", 40_000_000),
        run_worker=_bool("RUN_WORKER", True),
        worker_poll_seconds=float(os.environ.get("WORKER_POLL_SECONDS", "1.0")),
        firm_concurrency_cap=_int("FIRM_CONCURRENCY_CAP", 1),
        job_lease_seconds=_int("JOB_LEASE_SECONDS", 120),
        heartbeat_seconds=_int("HEARTBEAT_SECONDS", 30),
        retry_base_seconds=_int("RETRY_BASE_SECONDS", 5),
        tesseract_cmd=os.environ.get("TESSERACT_CMD", "tesseract"),
        ocr_dpi=_int("OCR_DPI", 200),
        preview_dpi=_int("PREVIEW_DPI", 110),
        session_days=_int("SESSION_DAYS", 7),
        cookie_secure=_bool("COOKIE_SECURE", False),
    )


settings = load_settings()

# The git commit of this build: set by Render at runtime, "dev" locally.
APP_VERSION = (os.environ.get("RENDER_GIT_COMMIT") or "dev")[:7]
