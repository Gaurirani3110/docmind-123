"""Document comparison built on Python's difflib with an optional AI narrative."""
from __future__ import annotations

import difflib
import re

from .. import schemas
from ..config import settings
from ..models import Document
from . import ai
from .extract import count_words
from .rag import tokenize


def _normalise(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _units(text: str) -> list[str]:
    text = (text or "").replace("\r\n", "\n")
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    units: list[str] = []
    for paragraph in paragraphs:
        paragraph = _normalise(paragraph)
        if len(paragraph) > 500:
            sentences = re.split(r"(?<=[.!?])\s+", paragraph)
            buffer = ""
            for sentence in sentences:
                if len(buffer) + len(sentence) > 420 and buffer:
                    units.append(buffer.strip())
                    buffer = ""
                buffer += sentence + " "
            if buffer.strip():
                units.append(buffer.strip())
        else:
            units.append(paragraph)
    return units[:500]


def _key(text: str) -> str:
    return re.sub(r"[^a-z0-9\u0900-\u097F ]+", "", text.lower())


def _similarity(text_a: str, text_b: str) -> float:
    tokens_a = tokenize(text_a)
    tokens_b = tokenize(text_b)
    if not tokens_a and not tokens_b:
        return 100.0
    if not tokens_a or not tokens_b:
        return 0.0
    matcher = difflib.SequenceMatcher(None, tokens_a, tokens_b, autojunk=False)
    return round(matcher.ratio() * 100, 1)


def compare(a: Document, b: Document, request: schemas.CompareIn) -> dict:
    units_a = _units(a.text)
    units_b = _units(b.text)
    if not units_a or not units_b:
        raise ValueError("Both documents need extractable text before they can be compared.")

    matcher = difflib.SequenceMatcher(
        None, [_key(u) for u in units_a], [_key(u) for u in units_b], autojunk=False
    )
    rows: list[dict] = []
    added_words = 0
    removed_words = 0
    changed_blocks = 0

    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        left = units_a[i1:i2]
        right = units_b[j1:j2]
        if tag == "equal":
            for left_text, right_text in zip(left, right):
                rows.append(
                    {"type": "same", "left": left_text, "right": right_text, "left_page": None, "right_page": None}
                )
        elif tag == "delete":
            for left_text in left:
                rows.append({"type": "removed", "left": left_text, "right": "", "left_page": None, "right_page": None})
                removed_words += count_words(left_text)
                changed_blocks += 1
        elif tag == "insert":
            for right_text in right:
                rows.append({"type": "added", "left": "", "right": right_text, "left_page": None, "right_page": None})
                added_words += count_words(right_text)
                changed_blocks += 1
        else:  # replace
            paired = min(len(left), len(right))
            for index in range(paired):
                rows.append(
                    {"type": "changed", "left": left[index], "right": right[index], "left_page": None, "right_page": None}
                )
                removed_words += count_words(left[index])
                added_words += count_words(right[index])
                changed_blocks += 1
            for left_text in left[paired:]:
                rows.append({"type": "removed", "left": left_text, "right": "", "left_page": None, "right_page": None})
                removed_words += count_words(left_text)
                changed_blocks += 1
            for right_text in right[paired:]:
                rows.append({"type": "added", "left": "", "right": right_text, "left_page": None, "right_page": None})
                added_words += count_words(right_text)
                changed_blocks += 1

    missing_left = [u for u in units_a if all(_key(u) != _key(other) for other in units_b)]
    missing_right = [u for u in units_b if all(_key(u) != _key(other) for other in units_a)]
    similarity = _similarity(a.text, b.text)
    shared = sum(1 for row in rows if row["type"] == "same")

    result = {
        "document_a": {"id": a.id, "title": a.title, "pages": a.page_count, "words": a.word_count},
        "document_b": {"id": b.id, "title": b.title, "pages": b.page_count, "words": b.word_count},
        "stats": {
            "similarity": similarity,
            "changed_blocks": changed_blocks,
            "added_words": added_words,
            "removed_words": removed_words,
            "shared_blocks": shared,
            "total_blocks": len(rows),
        },
        "rows": rows[:700],
        "missing": {
            "only_in_a": missing_left[:15],
            "only_in_b": missing_right[:15],
            "counts": {"only_in_a": len(missing_left), "only_in_b": len(missing_right)},
        },
        "ai_summary": None,
        "ai_used": False,
        "notes": [],
    }

    local_summary = (
        f"The documents are {similarity}% similar by token overlap. "
        f"{shared} matching section(s) were found, {changed_blocks} section(s) changed, "
        f"{added_words} words were added and {removed_words} words were removed. "
        f"{len(missing_left)} block(s) appear only in “{a.title}” and "
        f"{len(missing_right)} only in “{b.title}”."
    )
    result["local_summary"] = local_summary

    if request.include_ai:
        if settings.ai_configured:
            try:
                excerpt_a = "\n".join(units_a)[:14000]
                excerpt_b = "\n".join(units_b)[:14000]
                prompt = f"""Compare these two document versions and explain the meaningful changes.

Document A: {a.title}
Document B: {b.title}
Similarity: {similarity}%
Added words: {added_words}; removed words: {removed_words}; changed blocks: {changed_blocks}

Write a concise review (max 250 words) with:
1. A one-paragraph verdict on how different the versions are.
2. The most important changes, additions and removals.
3. Any information missing from one version that a reader should know.

Do not mention word counts mechanically; focus on meaning. Do not invent facts.

--- DOCUMENT A ---
{excerpt_a}

--- DOCUMENT B ---
{excerpt_b}
"""
                result["ai_summary"] = ai.chat(
                    [
                        {"role": "system", "content": "You are a meticulous document comparison analyst. Be concise and factual."},
                        {"role": "user", "content": prompt},
                    ],
                    temperature=0.2,
                    max_tokens=1200,
                )
                result["ai_used"] = True
            except (ai.AIError, ai.AIUnavailable) as exc:
                result["notes"].append(f"AI narrative unavailable: {exc}")
        else:
            result["notes"].append(
                "AI is not configured, so this comparison uses a local structural diff. "
                "Add AI_API_KEY to backend/.env for a written change analysis."
            )
    return result
