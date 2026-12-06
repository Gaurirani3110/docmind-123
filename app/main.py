"""DocMind FastAPI application."""
from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .config import BACKEND_DIR, settings
from .database import SessionLocal, init_db
from .routers import (
    auth,
    chat,
    compare,
    convert,
    dashboard,
    documents,
    outputs,
    settings as settings_router,
    smartpage,
    study,
    system,
)
from .seed import seed_demo


@asynccontextmanager
async def lifespan(_app: FastAPI):
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    settings.uploads_dir.mkdir(parents=True, exist_ok=True)
    settings.outputs_dir.mkdir(parents=True, exist_ok=True)
    init_db()
    with SessionLocal() as db:
        try:
            seed_demo(db)
        except Exception:  # noqa: BLE001 - never prevent the API from starting
            db.rollback()
    yield


app = FastAPI(
    title="DocMind API",
    description="AI-powered document intelligence: SmartPage, chat, study tools and conversion.",
    version="1.0.0",
    lifespan=lifespan,
    docs_url="/api/docs",
    redoc_url="/api/redoc",
    openapi_url="/api/openapi.json",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    return response


@app.exception_handler(Exception)
async def unhandled_exception(_request: Request, exc: Exception):
    # Never leak stack traces or secrets to the browser.
    return JSONResponse(
        status_code=500,
        content={"detail": "An unexpected server error occurred. Please try again."},
    )


for router in (
    auth.router,
    system.router,
    dashboard.router,
    documents.router,
    smartpage.router,
    chat.router,
    study.router,
    compare.router,
    convert.router,
    outputs.router,
    settings_router.router,
):
    app.include_router(router, prefix=settings.api_prefix)


@app.get("/api", include_in_schema=False)
@app.get("/api/", include_in_schema=False)
def api_root():
    return {
        "name": "DocMind API",
        "version": "1.0.0",
        "docs": "/api/docs",
        "health": "/api/system/health",
    }


FRONTEND_DIST = BACKEND_DIR.parent / "frontend" / "dist"
if FRONTEND_DIST.exists() and (FRONTEND_DIST / "index.html").exists():
    assets = FRONTEND_DIST / "assets"
    if assets.exists():
        app.mount("/assets", StaticFiles(directory=str(assets)), name="assets")

    @app.get("/{full_path:path}", include_in_schema=False)
    def spa(full_path: str):
        if full_path.startswith("api/"):
            return JSONResponse(status_code=404, content={"detail": "Not found."})
        target = (FRONTEND_DIST / full_path).resolve()
        try:
            target.relative_to(FRONTEND_DIST.resolve())
        except ValueError:
            return JSONResponse(status_code=404, content={"detail": "Not found."})
        if full_path and target.is_file():
            return FileResponse(target)
        return FileResponse(FRONTEND_DIST / "index.html")

else:

    @app.get("/", include_in_schema=False)
    def root():
        return {
            "name": "DocMind API",
            "message": "API is running. Start the React dev server with `npm run dev` in frontend/, "
            "or build it so FastAPI can serve the app.",
            "docs": "/api/docs",
        }


def run() -> None:  # pragma: no cover - convenience entry point
    import uvicorn

    uvicorn.run("app.main:app", host="127.0.0.1", port=8000, reload=True)


if __name__ == "__main__":  # pragma: no cover
    run()
