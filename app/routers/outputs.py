"""Generated-output history and downloads."""
from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..database import get_db
from ..deps import get_current_user
from ..models import Output, User
from ..utils import serialize_output

router = APIRouter(prefix="/outputs", tags=["outputs"])

MEDIA_TYPES = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "txt": "text/plain",
    "md": "text/markdown",
}


@router.get("")
def list_outputs(
    kind: str = Query(default="", max_length=40),
    limit: int = Query(default=30, ge=1, le=100),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    statement = select(Output).where(Output.user_id == user.id)
    if kind:
        statement = statement.where(Output.kind == kind)
    outputs = list(db.scalars(statement.order_by(Output.created_at.desc()).limit(limit)))
    return {"items": [serialize_output(output) for output in outputs]}


@router.get("/{output_id}/download")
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
        raise HTTPException(status_code=410, detail="This file is no longer available.")
    return FileResponse(
        path,
        media_type=MEDIA_TYPES.get(output.format, "application/octet-stream"),
        filename=output.filename,
    )


@router.delete("/{output_id}")
def delete_output(
    output_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    output = db.get(Output, output_id)
    if output is None or output.user_id != user.id:
        raise HTTPException(status_code=404, detail="Output not found.")
    try:
        Path(output.path).unlink(missing_ok=True)
    except OSError:
        pass
    db.delete(output)
    db.commit()
    return {"message": "Output deleted."}
