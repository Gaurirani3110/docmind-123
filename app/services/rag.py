"""Lightweight retrieval for document chat.

Chunks and (optional) embeddings are stored in the relational database. This
keeps the project easy to run while still providing semantic retrieval when an
embedding model is configured. Keyword scoring is always available as a
fallback, so citations never depend on a third-party service.
"""
from __future__ import annotations

import math
import re
from collections import Counter

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from ..config import settings
from ..models import Document, DocumentChunk
from . import ai
from .extract import ExtractionResult

STOPWORDS = {
    "a", "an", "the", "and", "or", "but", "if", "then", "than", "so", "of", "to",
    "in", "on", "for", "with", "as", "at", "by", "from", "is", "are", "was",
    "were", "be", "been", "being", "it", "its", "this", "that", "these", "those",
    "i", "you", "he", "she", "we", "they", "me", "him", "her", "us", "them",
    "my", "your", "our", "their", "what", "which", "who", "whom", "when", "where",
    "why", "how", "do", "does", "did", "can", "could", "should", "would", "will",
    "shall", "may", "might", "have", "has", "had", "not", "no", "yes", "about",
    "into", "over", "under", "between", "also", "there", "here", "any", "all",
    "more", "most", "some", "such", "very", "just", "up", "down", "out", "per",
}


def tokenize(text: str) -> list[str]:
    return [
        token
        for token in re.findall(r"[a-zA-Z0-9\u0900-\u097F]{2,}", text.lower())
        if token not in STOPWORDS
    ]


def _split_long(text: str, limit: int) -> list[str]:
    if len(text) <= limit:
        return [text]
    sentences = re.split(r"(?<=[.!?])\s+", text)
    parts: list[str] = []
    buffer = ""
    for sentence in sentences:
        if len(buffer) + len(sentence) > limit and buffer:
            parts.append(buffer.strip())
            buffer = ""
        if len(sentence) > limit:
            for idx in range(0, len(sentence), limit):
                parts.append(sentence[idx : idx + limit].strip())
        else:
            buffer += sentence + " "
    if buffer.strip():
        parts.append(buffer.strip())
    return [part for part in parts if part]


def chunk_blocks(blocks, *, target: int = 950, overlap: int = 100) -> list[dict]:
    chunks: list[dict] = []
    buffer = ""
    page = 1
    for block in blocks:
        text = (block.text or "").strip()
        if not text:
            continue
        if len(buffer) + len(text) + 1 > target and buffer:
            chunks.append({"page": page, "content": buffer.strip()})
            tail = buffer[-overlap:] if overlap else ""
            buffer = (tail + "\n" + text).strip()
            page = block.page
            continue
        if not buffer:
            page = block.page
        buffer += ("\n" if buffer else "") + text
        if len(buffer) >= target:
            for piece in _split_long(buffer, target):
                chunks.append({"page": page, "content": piece})
            buffer = ""
    if buffer.strip():
        chunks.append({"page": page, "content": buffer.strip()})
    # Hard cap keeps uploads responsive for very large documents.
    return chunks[:180]


def index_document(db: Session, document: Document, result: ExtractionResult) -> int:
    db.execute(delete(DocumentChunk).where(DocumentChunk.document_id == document.id))
    raw_chunks = chunk_blocks(result.blocks)
    if not raw_chunks:
        raw_chunks = [{"page": 1, "content": result.text[:2000]}]
    embeddings: list[list[float] | None] = [None] * len(raw_chunks)
    if settings.ai_configured and settings.enable_embeddings:
        try:
            embeddings = list(ai.embed([c["content"] for c in raw_chunks]))
            if len(embeddings) != len(raw_chunks):
                embeddings = [None] * len(raw_chunks)
        except (ai.AIError, ai.AIUnavailable):
            embeddings = [None] * len(raw_chunks)

    for idx, chunk in enumerate(raw_chunks):
        db.add(
            DocumentChunk(
                document_id=document.id,
                page=chunk["page"],
                chunk_index=idx,
                content=chunk["content"],
                embedding=embeddings[idx],
            )
        )
    db.commit()
    return len(raw_chunks)


def document_chunks(db: Session, document_ids: list[str]) -> list[DocumentChunk]:
    if not document_ids:
        return []
    statement = (
        select(DocumentChunk)
        .where(DocumentChunk.document_id.in_(document_ids))
        .order_by(DocumentChunk.document_id, DocumentChunk.chunk_index)
    )
    return list(db.scalars(statement))


def _cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if not norm_a or not norm_b:
        return 0.0
    return dot / (norm_a * norm_b)


def retrieve(
    db: Session,
    documents: list[Document],
    query: str,
    *,
    top_k: int = 6,
) -> list[dict]:
    document_ids = [doc.id for doc in documents]
    chunks = document_chunks(db, document_ids)
    if not chunks:
        return []
    title_map = {doc.id: doc.title for doc in documents}

    query_tokens = tokenize(query)
    query_set = set(query_tokens)
    document_frequency: Counter[str] = Counter()
    tokenized: list[list[str]] = []
    for chunk in chunks:
        tokens = tokenize(chunk.content)
        tokenized.append(tokens)
        document_frequency.update(set(tokens))

    embedding_scores: list[float] = [0.0] * len(chunks)
    semantic = False
    if settings.ai_configured and settings.enable_embeddings and query_tokens:
        try:
            query_vector = ai.embed([query])[0]
            embedding_scores = [
                _cosine(query_vector, chunk.embedding) if chunk.embedding else 0.0
                for chunk in chunks
            ]
            semantic = any(score > 0 for score in embedding_scores)
        except (ai.AIError, ai.AIUnavailable):
            semantic = False

    total = len(chunks)
    scored: list[tuple[float, DocumentChunk]] = []
    lowered_query = query.lower().strip()
    for chunk, tokens, embed_score in zip(chunks, tokenized, embedding_scores):
        counts = Counter(tokens)
        keyword = 0.0
        for token in query_set:
            if counts.get(token):
                idf = math.log((total + 1) / (document_frequency.get(token, 0) + 1)) + 1
                keyword += (1 + math.log(counts[token])) * idf
        if lowered_query and lowered_query in chunk.content.lower():
            keyword += 4.0
        position_bonus = max(0.0, 0.5 - chunk.chunk_index * 0.01)
        score = keyword + position_bonus * 0.2 + embed_score * 3.2
        if score > 0:
            scored.append((score, chunk))

    scored.sort(key=lambda pair: pair[0], reverse=True)

    # Ensure multiple documents are represented when the question spans them.
    picked: list[tuple[float, DocumentChunk]] = []
    seen_docs: set[str] = set()
    for score, chunk in scored:
        if chunk.document_id not in seen_docs and len(picked) < min(top_k, len(documents)):
            picked.append((score, chunk))
            seen_docs.add(chunk.document_id)
    for score, chunk in scored:
        if len(picked) >= top_k:
            break
        if all(existing.id != chunk.id for _, existing in picked):
            picked.append((score, chunk))

    results: list[dict] = []
    for score, chunk in picked[:top_k]:
        snippet = re.sub(r"\s+", " ", chunk.content).strip()
        results.append(
            {
                "document_id": chunk.document_id,
                "title": title_map.get(chunk.document_id, "Document"),
                "page": chunk.page,
                "content": chunk.content.strip(),
                "snippet": snippet[:320] + ("…" if len(snippet) > 320 else ""),
                "score": round(float(score), 3),
                "semantic": semantic,
            }
        )
    return results


def build_context(sources: list[dict]) -> str:
    parts: list[str] = []
    for idx, source in enumerate(sources, start=1):
        parts.append(
            f"[{idx}] Document: {source['title']} | Page: {source['page']}\n"
            f"{source['content']}"
        )
    return "\n\n---\n\n".join(parts)
