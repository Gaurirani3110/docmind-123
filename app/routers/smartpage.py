"""SmartPage conversion routes."""
from __future__ import annotations

import re
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from ..config import settings
from ..database import get_db
from ..deps import get_current_user
from ..models import Output, User, new_id
from ..schemas import SmartPageGenerateIn, SmartPageRenderIn
from ..services import smartpage
from ..services.extract import extract_file
from ..utils import get_user_document, log_activity, record_output, serialize_output

router = APIRouter(prefix="/smartpage", tags=["smartpage"])


def _base_name(title: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|]+', "", title).strip()
    return (cleaned or "SmartPage")[:90]


def _ensure_ready(document) -> None:
    if document.status != "processed":
        raise HTTPException(
            status_code=409,
            detail="This document is not processed yet. Reprocess it from the library first.",
        )
    if not (document.text or "").strip():
        raise HTTPException(status_code=422, detail="This document has no extractable text.")


def _record_outputs(
    db: Session,
    user: User,
    document,
    result: smartpage.SmartResult,
    options,
    *,
    pdf_path: Path,
    docx_path: Path,
    edited: bool = False,
) -> dict:
    title = result.blocks[0]["text"] if result.blocks else document.title
    base = _base_name(title)
    label = "SmartPage Edited" if edited else f"SmartPage {options.mode.title()}"
    display = _base_name(f"{label} - {base}")
    meta = {
        "mode": options.mode,
        "engine": result.engine,
        "fit": result.fit,
        "page_count": result.page_count,
        "font_size_used": result.font_size_used,
        "word_count": result.word_count,
        "source_words": result.meta.get("source_words"),
        "compression_percent": result.meta.get("compression_percent"),
        "reading_minutes": result.meta.get("reading_minutes"),
        "edited": edited,
        "options": options.model_dump(),
        "notes": result.notes,
        "fit_message": result.fit_message,
        "title": title,
    }
    pdf_output = record_output(
        db, user, kind="smartpage", fmt="pdf", filename=f"{display}.pdf",
        path=pdf_path, document_id=document.id, meta=meta,
    )
    docx_output = record_output(
        db, user, kind="smartpage", fmt="docx", filename=f"{display}.docx",
        path=docx_path, document_id=document.id, meta=meta,
    )
    db.commit()
    return {
        "pdf": serialize_output(pdf_output),
        "docx": serialize_output(docx_output),
    }


def _result_payload(result: smartpage.SmartResult, outputs: dict, document) -> dict:
    return {
        "document": {"id": document.id, "title": document.title},
        "blocks": result.blocks,
        "engine": result.engine,
        "notes": result.notes,
        "fit": result.fit,
        "fit_message": result.fit_message,
        "page_count": result.page_count,
        "font_size_used": result.font_size_used,
        "word_count": result.word_count,
        "meta": result.meta,
        "outputs": outputs,
    }


def _extraction_for(document):
    try:
        return extract_file(Path(document.stored_path))
    except Exception as exc:  # noqa: BLE001 - stored text is a safe fallback
        return type(
            "Extraction",
            (),
            {
                "blocks": [
                    type(
                        "Block",
                        (),
                        {"text": document.text, "type": "paragraph", "level": 1, "page": 1},
                    )()
                ],
                "text": document.text,
                "pages": [document.text],
                "page_count": document.page_count,
                "word_count": document.word_count,
                "notes": [f"Structure could not be re-read ({exc}); used the stored text."],
            },
        )()


@router.post("/generate")
def generate_smartpage(
    payload: SmartPageGenerateIn,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    document = get_user_document(db, user, payload.document_id)
    _ensure_ready(document)
    extraction = _extraction_for(document)
    folder = settings.outputs_dir / user.id
    folder.mkdir(parents=True, exist_ok=True)
    stamp = new_id()[:10]
    pdf_path = folder / f"smartpage-{stamp}.pdf"
    docx_path = folder / f"smartpage-{stamp}.docx"
    result = smartpage.build(document, extraction, payload.options, pdf_path, docx_path)
    outputs = _record_outputs(
        db, user, document, result, payload.options,
        pdf_path=pdf_path, docx_path=docx_path,
    )
    log_activity(
        db, user, "smartpage", f"Created {payload.options.mode} SmartPage",
        f"{document.title} · {result.page_count} page(s) · {result.engine}",
        commit=True,
    )
    return _result_payload(result, outputs, document)


@router.post("/render")
def render_smartpage(
    payload: SmartPageRenderIn,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    document = get_user_document(db, user, payload.document_id)
    _ensure_ready(document)
    blocks = [block.model_dump() for block in payload.blocks]
    if not blocks:
        raise HTTPException(status_code=422, detail="Add at least one content block.")
    folder = settings.outputs_dir / user.id
    folder.mkdir(parents=True, exist_ok=True)
    stamp = new_id()[:10]
    pdf_path = folder / f"smartpage-{stamp}.pdf"
    docx_path = folder / f"smartpage-{stamp}.docx"
    result = smartpage.render_blocks_only(
        document, blocks, payload.options, pdf_path, docx_path,
        source_words=document.word_count,
    )
    outputs = _record_outputs(
        db, user, document, result, payload.options,
        pdf_path=pdf_path, docx_path=docx_path, edited=True,
    )
    log_activity(
        db, user, "smartpage", "Edited a SmartPage",
        f"{document.title} · {result.page_count} page(s)", commit=True,
    )
    return _result_payload(result, outputs, document)


@router.get("/outputs/{output_id}/download")
def download_output(
    output_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    output = db.get(Output, output_id)
    if output is None or output.user_id != user.id:
        raise HTTPException(status_code=404, detail="Output not found.")
    path = Path(output.path)
    if not path.exists():
        raise HTTPException(status_code=410, detail="This generated file is no longer available.")
    media = {
        "pdf": "application/pdf",
        "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "txt": "text/plain",
        "md": "text/markdown",
    }.get(output.format, "application/octet-stream")
    return FileResponse(path, media_type=media, filename=output.filename)
