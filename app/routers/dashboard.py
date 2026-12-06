"""Dashboard summary data."""
from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..config import settings
from ..database import get_db
from ..deps import get_current_user
from ..models import Activity, Conversation, Document, User
from ..services import converters
from ..utils import iso, serialize_document

router = APIRouter(prefix="/dashboard", tags=["dashboard"])


@router.get("")
def dashboard(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    base = select(Document).where(Document.user_id == user.id)
    total = db.scalar(select(func.count()).select_from(base.subquery())) or 0
    processed = (
        db.scalar(
            select(func.count()).select_from(
                base.where(Document.status == "processed").subquery()
            )
        )
        or 0
    )
    failed = (
        db.scalar(
            select(func.count()).select_from(base.where(Document.status == "failed").subquery())
        )
        or 0
    )
    pages = db.scalar(
        select(func.coalesce(func.sum(Document.page_count), 0)).where(Document.user_id == user.id)
    ) or 0
    words = db.scalar(
        select(func.coalesce(func.sum(Document.word_count), 0)).where(Document.user_id == user.id)
    ) or 0
    storage = db.scalar(
        select(func.coalesce(func.sum(Document.size_bytes), 0)).where(Document.user_id == user.id)
    ) or 0
    chats = db.scalar(
        select(func.count()).select_from(
            select(Conversation).where(Conversation.user_id == user.id).subquery()
        )
    ) or 0

    recent_documents = list(
        db.scalars(
            select(Document)
            .where(Document.user_id == user.id)
            .order_by(Document.created_at.desc())
            .limit(6)
        )
    )
    activities = list(
        db.scalars(
            select(Activity)
            .where(Activity.user_id == user.id)
            .order_by(Activity.created_at.desc())
            .limit(8)
        )
    )
    recent_chats = list(
        db.scalars(
            select(Conversation)
            .where(Conversation.user_id == user.id)
            .order_by(Conversation.updated_at.desc())
            .limit(3)
        )
    )

    return {
        "user": {"id": user.id, "name": user.name, "email": user.email},
        "stats": {
            "documents": total,
            "processed": processed,
            "failed": failed,
            "pages": int(pages),
            "words": int(words),
            "storage_bytes": int(storage),
            "conversations": chats,
        },
        "recent_documents": [serialize_document(doc) for doc in recent_documents],
        "activities": [
            {
                "id": activity.id,
                "kind": activity.kind,
                "title": activity.title,
                "detail": activity.detail,
                "created_at": iso(activity.created_at),
            }
            for activity in activities
        ],
        "recent_chats": [
            {
                "id": chat.id,
                "title": chat.title,
                "updated_at": iso(chat.updated_at),
                "document_ids": chat.document_ids or [],
            }
            for chat in recent_chats
        ],
        "ai": settings.ai_public_status,
        "conversion": converters.capabilities(),
    }
