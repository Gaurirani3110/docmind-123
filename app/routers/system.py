"""Public system health and capability information."""
from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy import text
from sqlalchemy.orm import Session

from ..config import settings
from ..database import get_db
from ..services import converters

router = APIRouter(prefix="/system", tags=["system"])


@router.get("/health")
def health(db: Session = Depends(get_db)):
    try:
        db.execute(text("SELECT 1"))
        database = "ok"
    except Exception:  # noqa: BLE001
        database = "error"
    return {"status": "ok" if database == "ok" else "degraded", "database": database}


@router.get("/status")
def status():
    return {
        "app": settings.app_name,
        "environment": settings.environment,
        "ai": settings.ai_public_status,
        "conversion": converters.capabilities(),
        "limits": {
            "max_upload_mb": settings.max_upload_mb,
            "allowed_extensions": [".pdf", ".docx", ".doc", ".txt", ".md"],
        },
        "database": "postgresql"
        if settings.resolved_database_url.startswith("postgresql")
        else "sqlite",
    }
