"""Application entry point: API + (on Render) the in-process worker."""

import logging
from contextlib import asynccontextmanager

from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from app.api import auth, chat, documents, firms, metrics, search
from app.config import APP_VERSION, settings
from app.db import close_pool, init_pool
from app.logging_setup import setup_logging
from app.migrate import run_migrations
from app.security import SESSION_COOKIE
from app.worker.runner import start_worker_thread

log = logging.getLogger("app")


@asynccontextmanager
async def lifespan(app: FastAPI):
    setup_logging()
    if not settings.database_url:
        raise RuntimeError("DATABASE_URL is not set")
    applied = run_migrations(settings.database_url)
    if applied:
        log.info("applied migrations: %s", ", ".join(applied))
    init_pool()

    worker = None
    if settings.run_worker:
        worker = start_worker_thread()
    yield
    if worker is not None:
        thread, stop_event = worker
        stop_event.set()
        thread.join(timeout=10)
    close_pool()


app = FastAPI(title="Practice Desk", lifespan=lifespan)
app.include_router(auth.router)
app.include_router(firms.router)
app.include_router(documents.router)
app.include_router(search.router)
app.include_router(chat.router)
app.include_router(metrics.router)


STATIC_DIR = Path(__file__).resolve().parent / "web" / "static"
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/", include_in_schema=False)
def root():
    return RedirectResponse("/app")


@app.get("/login", include_in_schema=False)
def login_page():
    return FileResponse(STATIC_DIR / "login.html")


@app.get("/app", include_in_schema=False)
def app_page(request: Request):
    # The page itself holds no data; every API call is checked on the server.
    if not request.cookies.get(SESSION_COOKIE):
        return RedirectResponse("/login")
    return FileResponse(STATIC_DIR / "app.html")


@app.get("/healthz")
def healthz():
    # The commit this instance runs (Render sets RENDER_GIT_COMMIT), so a
    # deploy can be verified from outside.
    return {"ok": True, "version": APP_VERSION}
