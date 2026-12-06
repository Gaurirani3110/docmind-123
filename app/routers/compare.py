"""Document comparison route."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from ..database import get_db
from ..deps import get_current_user
from ..models import User
from ..schemas import CompareIn
from ..services import compare as compare_service
from ..utils import get_user_document, log_activity

router = APIRouter(prefix="/compare", tags=["compare"])


@router.post("")
def compare_documents(
    payload: CompareIn,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    document_a = get_user_document(db, user, payload.document_a_id)
    document_b = get_user_document(db, user, payload.document_b_id)
    if document_a.id == document_b.id:
        raise HTTPException(status_code=422, detail="Choose two different documents.")
    for document in (document_a, document_b):
        if document.status != "processed" or not (document.text or "").strip():
            raise HTTPException(
                status_code=409,
                detail=f"“{document.title}” is not ready for comparison.",
            )
    try:
        result = compare_service.compare(document_a, document_b, payload)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    log_activity(
        db,
        user,
        "compare",
        "Compared two documents",
        f"{document_a.title} vs {document_b.title}",
        commit=True,
    )
    return result
