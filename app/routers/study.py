"""Study Studio route."""
from __future__ import annotations

import re
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import settings
from ..database import get_db
from ..deps import get_current_user
from ..models import Document, User, new_id
from ..schemas import StudyGenerateIn
from ..services import ai, study
from ..utils import log_activity, record_output, serialize_output

router = APIRouter(prefix="/study", tags=["study"])


@router.post("/generate")
def generate_study_material(
    payload: StudyGenerateIn,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if not settings.ai_configured:
        raise HTTPException(
            status_code=503,
            detail={
                "message": "Study Studio needs an AI provider. Add AI_API_KEY to backend/.env and restart the server.",
                "setup_required": True,
            },
        )
    documents = list(
        db.scalars(
            select(Document).where(
                Document.user_id == user.id, Document.id.in_(payload.document_ids)
            )
        )
    )
    if len(documents) != len(payload.document_ids):
        raise HTTPException(status_code=404, detail="One or more documents were not found.")
    for document in documents:
        if document.status != "processed" or not (document.text or "").strip():
            raise HTTPException(
                status_code=409,
                detail=f"“{document.title}” is not ready. Reprocess it from the library.",
            )
    # Keep the requested order.
    lookup = {doc.id: doc for doc in documents}
    documents = [lookup[doc_id] for doc_id in payload.document_ids if doc_id in lookup]

    try:
        result = study.generate(documents, payload)
    except ai.AIUnavailable as exc:
        raise HTTPException(
            status_code=503, detail={"message": str(exc), "setup_required": True}
        ) from exc
    except ai.AIError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    folder = settings.outputs_dir / user.id
    folder.mkdir(parents=True, exist_ok=True)
    stamp = new_id()[:10]
    safe_title = re.sub(r'[\\/:*?"<>|]+', "", result["title"]).strip()[:90] or "Study notes"
    markdown_path = folder / f"study-{stamp}.md"
    markdown_path.write_text(result["markdown"], encoding="utf-8")
    output = record_output(
        db,
        user,
        kind="study",
        fmt="md",
        filename=f"{safe_title}.md",
        path=markdown_path,
        document_id=documents[0].id if len(documents) == 1 else None,
        meta={
            "tool": result["tool"],
            "title": result["title"],
            "documents": [doc.id for doc in documents],
            "language": payload.language,
            **result.get("meta", {}),
        },
    )
    db.commit()
    log_activity(
        db, user, "study", f"Generated {result['tool'].replace('_', ' ')}",
        ", ".join(doc.title for doc in documents), commit=True,
    )
    return {
        "tool": result["tool"],
        "payload": result["payload"],
        "markdown": result["markdown"],
        "title": result["title"],
        "meta": result["meta"],
        "output": serialize_output(output),
    }
