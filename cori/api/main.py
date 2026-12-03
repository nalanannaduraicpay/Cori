"""FastAPI application: API + review UI.

    uvicorn cori.api.main:app --reload
"""
from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles

from cori.api.console_routes import router as console_router
from cori.api.routes import router
from cori.config import ROOT
from cori.db import store
from cori.parsing.parser import close_parser, get_parser

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger(__name__)
STATIC = Path(__file__).parent / "static"
CONSOLE = ROOT / "web" / "dist"


@asynccontextmanager
async def lifespan(_app: FastAPI):
    try:  # Cori's own tables are created if missing; reference data comes from scripts/seed_mock_db.py
        store.create_schema()
        if not store.list_vendors(1):
            log.warning("no vendors for firm 1 in %s; run python scripts/seed_mock_db.py", store.db_url())
    except Exception:
        log.exception("could not prepare the database (%s)", store.db_url())
    get_parser().warm_up()  # start the LiteParse worker pools before the first upload
    yield
    close_parser()


app = FastAPI(
    lifespan=lifespan,
    title="Cori Invoice Review API",
    version="2.0.0",
    description="Cori replaces the Chrome River invoice workflow for IAS: upload a foreign counsel invoice, "
                "Cori reads it (LiteParse, OCR when needed), checks it against the vendor master and billing "
                "history, splits it across matters and routes it: AUTO_APPROVE (straight to the attorney "
                "approvers) or AP_REVIEW (an AP clerk looks first). Cori never releases a payment.",
)
app.include_router(router)
app.include_router(console_router)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.get("/", include_in_schema=False)
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/console", include_in_schema=False)
@app.get("/console/{path:path}", include_in_schema=False)
def console(path: str = ""):
    """The React console (web/), once built with ``npm run build``; in development use ``npm run dev``."""
    if not (CONSOLE / "index.html").exists():
        return HTMLResponse("<p>The console is not built yet. In <code>web/</code> run <code>npm install</code> and "
                            "<code>npm run build</code>, or <code>npm run dev</code> for development.</p>", 404)
    target = (CONSOLE / path).resolve()
    if path and target.is_file() and target.is_relative_to(CONSOLE.resolve()):
        return FileResponse(target)
    return FileResponse(CONSOLE / "index.html")
