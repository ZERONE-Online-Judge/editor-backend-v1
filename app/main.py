import logging
from contextlib import asynccontextmanager
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.exceptions import RequestValidationError
from . import hdd_store
from . import shared_folders, auth, collaboration, downloads, jobs, problems, packages, folders, zoj, library, revision_updates, revision_history, blob_text_formats
from .config import get_settings
from . import judge_cache, inbox, core_admin, judge_bridge, public_judge_status
from .db import Base, engine


@asynccontextmanager
async def lifespan(app):
    hdd_store.active(get_settings().data_dir)
    app.state.public_judge_status = public_judge_status.PublicJudgeStatus()
    if get_settings().env != "production":
        Base.metadata.create_all(engine)
    access = logging.getLogger("uvicorn.access")
    access.addFilter(judge_cache.omit_ticket_logs)
    try:
        yield
    finally:
        access.removeFilter(judge_cache.omit_ticket_logs)


app = FastAPI(title="ZOJ Editor API", version="0.1.0", lifespan=lifespan,
              dependencies=[Depends(auth.check_browser_request)])


app.add_middleware(hdd_store.ReadLifetime)


@app.exception_handler(hdd_store.CapacityError)
async def storage_full(request, error):
    return JSONResponse({"error": {"code": "storage_full", "message": str(error)}}, status_code=507)


@app.exception_handler(HTTPException)
async def http_error(request, error):
    detail = error.detail if isinstance(error.detail, dict) else {"code": "http_error", "message": str(error.detail)}
    return JSONResponse({"error": detail}, status_code=error.status_code)


@app.exception_handler(RequestValidationError)
async def invalid_request(request, error):
    return JSONResponse({"error": {"code": "invalid_request", "message": "입력 값을 확인해 주세요."}}, status_code=422)


@app.middleware("http")
async def response_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "same-origin"
    return response


@app.get("/api/health")
def health():
    import os
    from sqlalchemy import text
    with engine.connect() as conn:
        conn.execute(text("SELECT 1"))
    return {"status": "ok", "service": "editor", "environment": get_settings().env,
            "release": os.environ.get("EDITOR_RELEASE_SHA", "legacy")}


app.include_router(auth.router)
app.include_router(inbox.router)
from . import auth_redirect
app.include_router(auth_redirect.router)
from . import password_auth
app.include_router(password_auth.router)
app.include_router(folders.router)
from . import folder_package_exports
app.include_router(folder_package_exports.router)
app.include_router(shared_folders.router)
app.include_router(problems.router)
app.include_router(blob_text_formats.router)
app.include_router(revision_updates.router)
app.include_router(revision_history.router)
app.include_router(downloads.router)
app.include_router(collaboration.router)
app.include_router(jobs.router)

app.include_router(packages.router)
from . import source_imports
app.include_router(source_imports.router)
app.include_router(zoj.router)
from . import zoj_problems
app.include_router(zoj_problems.router)
app.include_router(library.router)
app.include_router(judge_bridge.router)
app.include_router(judge_cache.router)
app.include_router(public_judge_status.router)
from . import service_master
app.include_router(service_master.router)
from . import admin_job_history
app.include_router(admin_job_history.router)
app.include_router(core_admin.router)
