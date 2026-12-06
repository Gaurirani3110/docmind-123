"""Small shared helpers for routers."""
from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path

from fastapi import HTTPException
from sqlalchemy.orm import Session

from .models import Activity, Document, Output, User


def iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat()


def serialize_user(user: User) -> dict:
    return {
        "id": user.id,
        "name": user.name,
        "email": user.email,
        "settings": user.settings or {},
        "created_at": iso(user.created_at),
    }


def serialize_document(document: Document, *, detail: bool = False) -> dict:
    payload = {
        "id": document.id,
        "title": document.title,
        "original_filename": document.original_filename,
        "mime": document.mime,
        "ext": document.ext,
        "size_bytes": document.size_bytes,
        "page_count": document.page_count,
        "word_count": document.word_count,
        "status": document.status,
        "category": document.category,
        "tags": document.tags or [],
        "error": document.error,
        "created_at": iso(document.created_at),
        "updated_at": iso(document.updated_at),
    }
    if detail:
        text = document.text or ""
        payload.update(
            {
                "text": text,
                "text_preview": text[:4000],
                "chunk_count": len(document.chunks),
            }
        )
    return payload


def serialize_output(output: Output) -> dict:
    return {
        "id": output.id,
        "document_id": output.document_id,
        "kind": output.kind,
        "format": output.format,
        "filename": output.filename,
        "meta": output.meta or {},
        "created_at": iso(output.created_at),
    }


def get_user_document(db: Session, user: User, document_id: str) -> Document:
    document = db.get(Document, document_id)
    if document is None or document.user_id != user.id:
        raise HTTPException(status_code=404, detail="Document not found.")
    return document


def log_activity(
    db: Session,
    user: User,
    kind: str,
    title: str,
    detail: str = "",
    *,
    commit: bool = False,
) -> Activity:
    activity = Activity(user_id=user.id, kind=kind, title=title[:255], detail=detail[:500])
    db.add(activity)
    if commit:
        db.commit()
    return activity


def record_output(
    db: Session,
    user: User,
    *,
    kind: str,
    fmt: str,
    filename: str,
    path: Path,
    document_id: str | None = None,
    meta: dict | None = None,
) -> Output:
    output = Output(
        user_id=user.id,
        document_id=document_id,
        kind=kind,
        format=fmt,
        filename=filename[:255],
        path=str(path),
        meta=meta or {},
    )
    db.add(output)
    return output


def safe_title(text: str, fallback: str = "Untitled") -> str:
    cleaned = re.sub(r"[\r\n\t]+", " ", text or "").strip()
    return cleaned[:120] or fallback
