"""Document library: uploads, extraction, metadata and downloads."""
from __future__ import annotations

import shutil
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy import String, cast, func, or_, select
from sqlalchemy.orm import Session

from ..config import settings
from ..database import get_db
from ..deps import get_current_user
from ..models import Document, DocumentChunk, Output, User
from ..schemas import DocumentUpdateIn
from ..services.extract import (
    ExtractionError,
    extract_file,
    safe_filename,
    validate_upload,
)
from ..services.rag import index_document
from ..utils import get_user_document, iso, log_activity, serialize_document

router = APIRouter(prefix="/documents", tags=["documents"])


def _split_tags(raw: str) -> list[str]:
    tags = [tag.strip()[:40] for tag in raw.split(",") if tag.strip()]
    output: list[str] = []
    for tag in tags:
        if tag.lower() not in {existing.lower() for existing in output}:
            output.append(tag)
    return output[:12]


def _process_document(document: Document, db: Session) -> None:
    path = Path(document.stored_path)
    document.status = "processing"
    document.error = None
    db.commit()
    try:
        result = extract_file(path)
        document.text = result.text[: settings.max_text_chars]
        document.page_count = result.page_count
        document.word_count = result.word_count
        document.status = "processed"
        document.error = None
        db.commit()
        index_document(db, document, result)
    except ExtractionError as exc:
        document.status = "failed"
        document.error = str(exc)[:1000]
        db.commit()
    except Exception as exc:  # noqa: BLE001
        document.status = "failed"
        document.error = f"Processing failed: {exc}"[:1000]
        db.commit()


@router.post("/upload", status_code=201)
def upload_document(
    file: UploadFile = File(...),
    category: str = Form(default="General"),
    tags: str = Form(default=""),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    filename = safe_filename(file.filename or "document")
    content = file.file.read()
    try:
        ext, mime = validate_upload(filename, content)
    except ExtractionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    from ..models import new_id

    document_id = new_id()
    folder = settings.uploads_dir / user.id
    folder.mkdir(parents=True, exist_ok=True)
    stored_path = folder / f"{document_id}{ext}"
    stored_path.write_bytes(content)

    title = Path(filename).stem.replace("_", " ").replace("-", " ").strip().title() or "Untitled"
    document = Document(
        id=document_id,
        user_id=user.id,
        title=title[:255],
        original_filename=filename,
        stored_path=str(stored_path),
        mime=mime,
        ext=ext,
        size_bytes=len(content),
        category=(category or "General").strip()[:80] or "General",
        tags=_split_tags(tags),
        status="processing",
    )
    db.add(document)
    db.commit()
    _process_document(document, db)
    db.refresh(document)
    log_activity(
        db,
        user,
        "upload",
        f"Uploaded {document.title}",
        f"{document.page_count} pages · {document.word_count:,} words"
        if document.status == "processed"
        else (document.error or "Processing failed"),
    )
    if document.status == "processed":
        log_activity(db, user, "process", f"Processed {document.title}", "Text indexed for chat and SmartPage")
    db.commit()
    return serialize_document(document, detail=True)


@router.get("")
def list_documents(
    search: str = Query(default="", max_length=200),
    category: str = Query(default="", max_length=80),
    status: str = Query(default="", max_length=24),
    sort: str = Query(default="newest", pattern="^(newest|oldest|name|size|words)$"),
    limit: int = Query(default=200, ge=1, le=500),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    statement = select(Document).where(Document.user_id == user.id)
    if search.strip():
        needle = f"%{search.strip()}%"
        statement = statement.where(
            or_(
                Document.title.ilike(needle),
                Document.original_filename.ilike(needle),
                Document.category.ilike(needle),
                cast(Document.tags, String).ilike(needle),
            )
        )
    if category.strip():
        statement = statement.where(Document.category == category.strip())
    if status.strip():
        statement = statement.where(Document.status == status.strip())
    if sort == "oldest":
        statement = statement.order_by(Document.created_at.asc())
    elif sort == "name":
        statement = statement.order_by(func.lower(Document.title).asc())
    elif sort == "size":
        statement = statement.order_by(Document.size_bytes.desc())
    elif sort == "words":
        statement = statement.order_by(Document.word_count.desc())
    else:
        statement = statement.order_by(Document.created_at.desc())
    documents = list(db.scalars(statement.limit(limit)))

    categories = list(
        db.scalars(
            select(Document.category)
            .where(Document.user_id == user.id)
            .distinct()
            .order_by(Document.category)
        )
    )
    return {
        "items": [serialize_document(document) for document in documents],
        "total": len(documents),
        "categories": categories or ["General"],
    }


@router.get("/{document_id}")
def get_document(
    document_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    document = get_user_document(db, user, document_id)
    return serialize_document(document, detail=True)


@router.get("/{document_id}/text")
def get_document_text(
    document_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    document = get_user_document(db, user, document_id)
    return {"id": document.id, "title": document.title, "text": document.text}


@router.patch("/{document_id}")
def update_document(
    document_id: str,
    payload: DocumentUpdateIn,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    document = get_user_document(db, user, document_id)
    if payload.title is not None:
        document.title = payload.title.strip()
    if payload.category is not None:
        document.category = payload.category.strip() or "General"
    if payload.tags is not None:
        document.tags = payload.tags
    db.commit()
    db.refresh(document)
    log_activity(db, user, "edit", f"Updated {document.title}", "Document details changed", commit=True)
    return serialize_document(document)


@router.delete("/{document_id}")
def delete_document(
    document_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    document = get_user_document(db, user, document_id)
    title = document.title
    outputs = list(db.scalars(select(Output).where(Output.document_id == document.id)))
    for output in outputs:
        try:
            Path(output.path).unlink(missing_ok=True)
        except OSError:
            pass
        db.delete(output)
    db.execute(
        DocumentChunk.__table__.delete().where(DocumentChunk.document_id == document.id)
    )
    try:
        Path(document.stored_path).unlink(missing_ok=True)
    except OSError:
        pass
    db.delete(document)
    db.commit()
    log_activity(db, user, "delete", f"Deleted {title}", "Document and its generated outputs removed", commit=True)
    return {"message": "Document deleted."}


@router.post("/{document_id}/reprocess")
def reprocess_document(
    document_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    document = get_user_document(db, user, document_id)
    if not Path(document.stored_path).exists():
        raise HTTPException(status_code=410, detail="The original file is no longer available.")
    _process_document(document, db)
    db.refresh(document)
    log_activity(
        db,
        user,
        "process",
        f"Reprocessed {document.title}",
        document.error or "Document re-indexed",
        commit=True,
    )
    return serialize_document(document, detail=True)


@router.get("/{document_id}/download")
def download_document(
    document_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    document = get_user_document(db, user, document_id)
    path = Path(document.stored_path)
    if not path.exists():
        raise HTTPException(status_code=410, detail="The original file is no longer available.")
    return FileResponse(
        path,
        media_type=document.mime,
        filename=document.original_filename,
    )


@router.get("/{document_id}/file")
def view_document_file(
    document_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    document = get_user_document(db, user, document_id)
    path = Path(document.stored_path)
    if not path.exists():
        raise HTTPException(status_code=410, detail="The original file is no longer available.")
    inline_types = {"application/pdf"}
    media_type = document.mime if document.mime in inline_types else "application/octet-stream"
    return FileResponse(path, media_type=media_type)
