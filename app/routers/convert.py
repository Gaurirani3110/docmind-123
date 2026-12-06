"""Standalone Word ⇄ PDF / text conversion routes."""
from __future__ import annotations

import re
import shutil
import tempfile
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from ..config import settings
from ..database import get_db
from ..deps import get_current_user
from ..models import User, new_id
from ..services import converters
from ..services.extract import ExtractionError, safe_filename, validate_upload
from ..utils import log_activity, record_output, serialize_output

router = APIRouter(prefix="/convert", tags=["convert"])


@router.get("/capabilities")
def conversion_capabilities():
    return converters.capabilities()


@router.post("")
def convert(
    file: UploadFile = File(...),
    target: str = Form(...),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    target = target.lower().strip().lstrip(".")
    if target not in {"pdf", "docx", "txt"}:
        raise HTTPException(status_code=422, detail="Target format must be PDF, DOCX or TXT.")
    filename = safe_filename(file.filename or "document")
    content = file.file.read()
    try:
        _ext, _mime = validate_upload(filename, content)
    except ExtractionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not content:
        raise HTTPException(status_code=400, detail="The uploaded file is empty.")

    folder = settings.outputs_dir / user.id
    folder.mkdir(parents=True, exist_ok=True)
    final_path = folder / f"convert-{new_id()[:12]}.{target}"

    with tempfile.TemporaryDirectory(prefix="docmind-conv-") as tmp:
        tmp_dir = Path(tmp)
        source_path = tmp_dir / filename
        source_path.write_bytes(content)
        try:
            result = converters.convert_file(source_path, target, tmp_dir)
        except ExtractionError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(
                status_code=500, detail=f"Conversion failed unexpectedly: {exc}"
            ) from exc
        shutil.copy2(result.output_path, final_path)

    display_stem = re.sub(r'[\\/:*?"<>|]+', "", Path(filename).stem).strip() or "document"
    display_name = f"{display_stem} (DocMind).{target}"
    output = record_output(
        db,
        user,
        kind="convert",
        fmt=target,
        filename=display_name,
        path=final_path,
        meta={
            "source": filename,
            "target": target,
            "method": result.method,
            "notes": result.notes,
            "page_count": result.page_count,
            "size_bytes": final_path.stat().st_size,
        },
    )
    db.commit()
    log_activity(
        db, user, "convert", f"Converted {filename}",
        f"to {target.upper()} via {result.method}", commit=True,
    )
    return {
        "output": serialize_output(output),
        "method": result.method,
        "notes": result.notes,
        "page_count": result.page_count,
        "size_bytes": final_path.stat().st_size,
        "source": filename,
        "target": target,
    }


@router.get("/outputs/{output_id}/download")
def download_conversion(
    output_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    from ..models import Output

    output = db.get(Output, output_id)
    if output is None or output.user_id != user.id:
        raise HTTPException(status_code=404, detail="Conversion not found.")
    path = Path(output.path)
    if not path.exists():
        raise HTTPException(status_code=410, detail="This converted file is no longer available.")
    media = {
        "pdf": "application/pdf",
        "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "txt": "text/plain",
    }.get(output.format, "application/octet-stream")
    return FileResponse(path, media_type=media, filename=output.filename)
