"""AI document chat with retrieval and persistent conversations."""
from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import settings
from ..database import get_db
from ..deps import get_current_user
from ..models import Conversation, Document, Message, User
from ..schemas import ChatIn, ConversationIn
from ..services import ai, rag
from ..utils import (
    get_user_document,
    iso,
    log_activity,
)

router = APIRouter(prefix="/chat", tags=["chat"])


def _serialize_message(message: Message) -> dict:
    return {
        "id": message.id,
        "role": message.role,
        "content": message.content,
        "sources": message.sources or [],
        "created_at": iso(message.created_at),
    }


def _serialize_conversation(
    conversation: Conversation,
    *,
    documents: list[Document] | None = None,
    messages: list[Message] | None = None,
) -> dict:
    docs = documents or []
    messages = messages or []
    last = messages[-1] if messages else None
    return {
        "id": conversation.id,
        "title": conversation.title,
        "document_ids": conversation.document_ids or [],
        "created_at": iso(conversation.created_at),
        "updated_at": iso(conversation.updated_at),
        "message_count": len(messages),
        "preview": (last.content[:180] if last else ""),
        "documents": [{"id": doc.id, "title": doc.title} for doc in docs],
    }


def _documents_for(db: Session, user: User, ids: list[str]) -> list[Document]:
    if not ids:
        return []
    statement = select(Document).where(
        Document.user_id == user.id, Document.id.in_(ids)
    )
    docs = list(db.scalars(statement))
    ordered = {doc.id: doc for doc in docs}
    result = [ordered[doc_id] for doc_id in ids if doc_id in ordered]
    if len(result) != len(ids):
        raise HTTPException(status_code=404, detail="One or more documents were not found.")
    for doc in result:
        if doc.status != "processed" or not (doc.text or "").strip():
            raise HTTPException(
                status_code=409,
                detail=f"“{doc.title}” is not ready for chat. Reprocess it first.",
            )
    return result


@router.get("/conversations")
def list_conversations(
    user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    conversations = list(
        db.scalars(
            select(Conversation)
            .where(Conversation.user_id == user.id)
            .order_by(Conversation.updated_at.desc())
        )
    )
    result = []
    for conversation in conversations:
        messages = list(conversation.messages)
        docs = _documents_for_safe(db, user, conversation.document_ids or [])
        result.append(
            _serialize_conversation(conversation, documents=docs, messages=messages)
        )
    return {"items": result}


def _documents_for_safe(db: Session, user: User, ids: list[str]) -> list[Document]:
    if not ids:
        return []
    docs = list(db.scalars(select(Document).where(Document.user_id == user.id, Document.id.in_(ids))))
    lookup = {doc.id: doc for doc in docs}
    return [lookup[doc_id] for doc_id in ids if doc_id in lookup]


@router.post("/conversations", status_code=201)
def create_conversation(
    payload: ConversationIn,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    docs = _documents_for(db, user, payload.document_ids)
    title = payload.title or (
        docs[0].title if len(docs) == 1 else f"{docs[0].title} + {len(docs) - 1} more"
    )
    conversation = Conversation(
        user_id=user.id,
        title=title[:255],
        document_ids=[doc.id for doc in docs],
    )
    db.add(conversation)
    db.commit()
    db.refresh(conversation)
    log_activity(
        db, user, "chat", "Started a document chat",
        ", ".join(doc.title for doc in docs), commit=True,
    )
    return _serialize_conversation(conversation, documents=docs, messages=[])


@router.get("/conversations/{conversation_id}")
def get_conversation(
    conversation_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    conversation = db.get(Conversation, conversation_id)
    if conversation is None or conversation.user_id != user.id:
        raise HTTPException(status_code=404, detail="Conversation not found.")
    docs = _documents_for_safe(db, user, conversation.document_ids or [])
    return {
        **_serialize_conversation(
            conversation, documents=docs, messages=list(conversation.messages)
        ),
        "messages": [_serialize_message(message) for message in conversation.messages],
    }


@router.delete("/conversations/{conversation_id}")
def delete_conversation(
    conversation_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    conversation = db.get(Conversation, conversation_id)
    if conversation is None or conversation.user_id != user.id:
        raise HTTPException(status_code=404, detail="Conversation not found.")
    db.delete(conversation)
    db.commit()
    return {"message": "Conversation deleted."}


@router.post("/conversations/{conversation_id}/messages")
def send_message(
    conversation_id: str,
    payload: ChatIn,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    conversation = db.get(Conversation, conversation_id)
    if conversation is None or conversation.user_id != user.id:
        raise HTTPException(status_code=404, detail="Conversation not found.")
    if not settings.ai_configured:
        raise HTTPException(
            status_code=503,
            detail={
                "message": "AI chat is not configured yet. Add AI_API_KEY to backend/.env and restart the server.",
                "setup_required": True,
            },
        )
    docs = _documents_for(db, user, conversation.document_ids or [])
    if not docs:
        raise HTTPException(status_code=409, detail="This conversation has no documents.")

    sources = rag.retrieve(db, docs, payload.content, top_k=6)
    if not sources:
        sources = []
    context = rag.build_context(sources) if sources else "No relevant excerpts were retrieved."
    history = list(conversation.messages)[-8:]
    system = (
        "You are DocMind, a careful document assistant. Answer ONLY from the provided "
        "source excerpts. Cite sources inline with [1], [2] matching the numbered "
        "excerpts. If the answer is not supported by the documents, say clearly: "
        "\"I couldn't find that in the selected documents.\" Never invent facts, "
        "names or numbers. Use concise Markdown with short paragraphs or bullets."
    )
    messages: list[dict[str, str]] = [{"role": "system", "content": system}]
    for message in history:
        if message.role in {"user", "assistant"}:
            messages.append({"role": message.role, "content": message.content[-4000:]})
    messages.append(
        {
            "role": "user",
            "content": (
                f"Question: {payload.content}\n\n"
                f"Source excerpts:\n{context}\n\n"
                "Answer using only these excerpts. Include page numbers in citations."
            ),
        }
    )

    try:
        answer = ai.chat(messages, temperature=0.2, max_tokens=1800)
    except ai.AIUnavailable as exc:
        raise HTTPException(
            status_code=503,
            detail={"message": str(exc), "setup_required": True},
        ) from exc
    except ai.AIError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    stored_sources = [
        {
            "document_id": source["document_id"],
            "title": source["title"],
            "page": source["page"],
            "snippet": source["snippet"],
            "score": source["score"],
        }
        for source in sources[:6]
    ]
    user_message = Message(
        conversation_id=conversation.id, role="user", content=payload.content
    )
    assistant_message = Message(
        conversation_id=conversation.id,
        role="assistant",
        content=answer,
        sources=stored_sources,
    )
    db.add_all([user_message, assistant_message])
    if not history:
        conversation.title = payload.content.strip()[:80] or conversation.title
    conversation.updated_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(assistant_message)
    log_activity(
        db, user, "chat", "Asked a document question",
        f"{conversation.title} · {len(stored_sources)} sources", commit=True,
    )
    return {
        "message": _serialize_message(assistant_message),
        "user_message": _serialize_message(user_message),
        "sources": stored_sources,
        "conversation": {"id": conversation.id, "title": conversation.title},
    }
