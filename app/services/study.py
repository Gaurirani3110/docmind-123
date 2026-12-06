"""Study Studio generators (notes, questions, flashcards, mind maps)."""
from __future__ import annotations

import json
import re

from .. import schemas
from ..models import Document
from . import ai
from ..config import settings

LANGUAGE_LABELS = {"en": "English", "hi": "Hindi (Devanagari)"}

TOOL_LABELS = {
    "notes": "AI Notes",
    "mcq": "Multiple-choice quiz",
    "short_questions": "Short-answer questions",
    "long_questions": "Long-answer questions",
    "flashcards": "Flashcards",
    "mindmap": "Mind map",
    "explanation": "Simple explanation",
}


def _context(documents: list[Document], limit: int = 28000) -> tuple[str, int]:
    parts: list[str] = []
    total = 0
    for doc in documents:
        text = doc.text or ""
        remaining = limit - total
        if remaining <= 0:
            break
        excerpt = text[:remaining]
        parts.append(f"=== DOCUMENT: {doc.title} ===\n{excerpt}")
        total += len(excerpt)
    return "\n\n".join(parts), total


def _system(language: str) -> str:
    return (
        "You are DocMind Study Studio, a patient expert tutor. "
        "Use only the supplied document content. Do not invent facts that are not "
        f"supported by the documents. Write in {LANGUAGE_LABELS[language]}. "
        "Return exactly the requested format."
    )


def _strip_json(text: str) -> str:
    return re.sub(r"```(?:json)?|```", "", text).strip()


def _require_list(value, field_name: str) -> list:
    if not isinstance(value, list) or not value:
        raise ai.AIError(f"The AI response did not include any {field_name}.")
    return value


def _normalise_mcq(data) -> dict:
    if isinstance(data, dict):
        questions = data.get("questions") or data.get("items")
    else:
        questions = data
    questions = _require_list(questions, "questions")
    cleaned = []
    for item in questions:
        if not isinstance(item, dict):
            continue
        question = str(item.get("question") or "").strip()
        options = item.get("options")
        if not question or not isinstance(options, list) or len(options) < 2:
            continue
        options = [str(option).strip() for option in options[:5]]
        answer_index = item.get("answer_index", item.get("correct_index", 0))
        try:
            answer_index = int(answer_index)
        except (TypeError, ValueError):
            answer_index = 0
        answer_index = max(0, min(answer_index, len(options) - 1))
        cleaned.append(
            {
                "question": question,
                "options": options,
                "answer_index": answer_index,
                "explanation": str(item.get("explanation") or "").strip(),
            }
        )
    if not cleaned:
        raise ai.AIError("The AI response did not include valid multiple-choice questions.")
    return {"questions": cleaned}


def _normalise_questions(data) -> dict:
    if isinstance(data, dict):
        items = data.get("questions") or data.get("items")
    else:
        items = data
    items = _require_list(items, "questions")
    cleaned = []
    for item in items:
        if isinstance(item, str):
            cleaned.append({"question": item, "answer": ""})
        elif isinstance(item, dict):
            question = str(item.get("question") or "").strip()
            answer = str(item.get("answer") or item.get("model_answer") or "").strip()
            if question:
                cleaned.append({"question": question, "answer": answer})
    if not cleaned:
        raise ai.AIError("The AI response did not include valid questions.")
    return {"questions": cleaned}


def _normalise_flashcards(data) -> dict:
    if isinstance(data, dict):
        cards = data.get("cards") or data.get("flashcards") or data.get("items")
    else:
        cards = data
    cards = _require_list(cards, "flashcards")
    cleaned = []
    for item in cards:
        if not isinstance(item, dict):
            continue
        front = str(item.get("front") or item.get("term") or "").strip()
        back = str(item.get("back") or item.get("definition") or "").strip()
        if front and back:
            cleaned.append({"front": front, "back": back})
    if not cleaned:
        raise ai.AIError("The AI response did not include valid flashcards.")
    return {"cards": cleaned}


def _normalise_mindmap(data) -> dict:
    if not isinstance(data, dict):
        raise ai.AIError("The AI response did not include a valid mind map.")
    root = str(data.get("root") or data.get("title") or "Document").strip()
    branches_raw = data.get("branches") or data.get("children") or []
    branches = []
    for branch in branches_raw:
        if isinstance(branch, str):
            branches.append({"title": branch, "children": []})
        elif isinstance(branch, dict):
            title = str(branch.get("title") or branch.get("name") or "").strip()
            children_raw = branch.get("children") or branch.get("points") or []
            children = []
            for child in children_raw[:8]:
                if isinstance(child, dict):
                    child_text = str(child.get("title") or child.get("name") or child.get("text") or "").strip()
                else:
                    child_text = str(child).strip()
                if child_text:
                    children.append(child_text)
            if title:
                branches.append({"title": title, "children": children})
    if not branches:
        raise ai.AIError("The AI response did not include mind-map branches.")
    return {"root": root, "branches": branches[:8]}


def normalize_payload(tool: str, data) -> dict:
    if tool == "mcq":
        return _normalise_mcq(data)
    if tool in {"short_questions", "long_questions"}:
        return _normalise_questions(data)
    if tool == "flashcards":
        return _normalise_flashcards(data)
    if tool == "mindmap":
        return _normalise_mindmap(data)
    raise ai.AIError("Unknown study tool.")


def generate_markdown(tool: str, payload: dict) -> str:
    if tool in {"notes", "explanation"}:
        return str(payload.get("content") or "").strip()
    if tool == "mcq":
        lines = ["# Multiple-choice quiz", ""]
        for index, question in enumerate(payload["questions"], start=1):
            lines.append(f"**{index}. {question['question']}**")
            for option_index, option in enumerate(question["options"]):
                marker = chr(65 + option_index)
                lines.append(f"- {marker}. {option}")
            correct = chr(65 + question["answer_index"])
            lines.append("")
            lines.append(f"**Answer:** {correct}")
            if question.get("explanation"):
                lines.append(f"_{question['explanation']}_")
            lines.append("")
        return "\n".join(lines)
    if tool in {"short_questions", "long_questions"}:
        lines = [f"# {TOOL_LABELS[tool]}", ""]
        for index, item in enumerate(payload["questions"], start=1):
            lines.append(f"**Q{index}. {item['question']}**")
            lines.append("")
            if item.get("answer"):
                lines.append(f"**Answer:** {item['answer']}")
                lines.append("")
        return "\n".join(lines)
    if tool == "flashcards":
        lines = ["# Flashcards", ""]
        for index, card in enumerate(payload["cards"], start=1):
            lines.append(f"**{index}. {card['front']}**")
            lines.append("")
            lines.append(card["back"])
            lines.append("")
        return "\n".join(lines)
    if tool == "mindmap":
        lines = [f"# {payload['root']}", ""]
        for branch in payload["branches"]:
            lines.append(f"## {branch['title']}")
            for child in branch["children"]:
                lines.append(f"- {child}")
            lines.append("")
        return "\n".join(lines)
    return json.dumps(payload, ensure_ascii=False, indent=2)


def generate(
    documents: list[Document],
    request: schemas.StudyGenerateIn,
) -> dict:
    if not settings.ai_configured:
        raise ai.AIUnavailable(
            "AI is not configured. Add AI_API_KEY to backend/.env and restart the server "
            "to use Study Studio."
        )
    context, used_chars = _context(documents)
    if not context.strip():
        raise ai.AIError("The selected documents have no extractable text.")
    language = request.language
    tool = request.tool
    focus = f"\nFocus the material on: {request.focus}" if request.focus else ""
    doc_titles = ", ".join(doc.title for doc in documents)
    common = (
        f"Documents: {doc_titles}\nLanguage: {LANGUAGE_LABELS[language]}\n"
        f"Requested amount: {request.count}\nDifficulty: {request.difficulty}{focus}\n\n"
        f"DOCUMENT CONTENT:\n{context}"
    )

    system = _system(language)

    if tool == "notes":
        prompt = f"""Create structured study notes from the documents below.

Use Markdown with:
- A short overview
- Clear headings and subheadings
- Definitions of key terms
- Important facts, formulas, dates or numbers
- A final "Quick revision" bullet list

Be faithful to the source; do not add outside facts. Aim for about {max(400, request.count * 60)} words.
{common}
"""
        content = ai.chat(
            [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
            temperature=0.3,
            max_tokens=3200,
        )
        return {
            "tool": tool,
            "payload": {"content": content},
            "markdown": content,
            "title": f"Study notes · {doc_titles}"[:180],
            "meta": {"documents": doc_titles, "language": language, "source_chars": used_chars},
        }

    if tool == "explanation":
        prompt = f"""Explain the document in simple, beginner-friendly language.

Use Markdown with:
- "In one sentence" overview
- A short everyday analogy (only if accurate)
- Step-by-step explanation of the main ideas
- "Why it matters" section
- Common misconceptions, if relevant

Keep it under 700 words. Do not invent facts.
{common}
"""
        content = ai.chat(
            [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
            temperature=0.35,
            max_tokens=2600,
        )
        return {
            "tool": tool,
            "payload": {"content": content},
            "markdown": content,
            "title": f"Simple explanation · {doc_titles}"[:180],
            "meta": {"documents": doc_titles, "language": language, "source_chars": used_chars},
        }

    if tool == "mcq":
        prompt = f"""Create {request.count} multiple-choice questions from the documents.

Rules:
- Exactly 4 options per question.
- Exactly one correct answer.
- Mix recall, understanding and application.
- Include a concise explanation for the correct answer.
- Avoid trick questions and "all of the above".
- Difficulty: {request.difficulty}.

Return JSON:
{{"questions":[{{"question":"...","options":["...","...","...","..."],"answer_index":0,"explanation":"..."}}]}}

{common}
"""
        data = ai.chat_json(
            [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
            temperature=0.4,
            max_tokens=3000,
        )
        payload = normalize_payload(tool, data)
        return {
            "tool": tool,
            "payload": payload,
            "markdown": generate_markdown(tool, payload),
            "title": f"MCQ quiz · {doc_titles}"[:180],
            "meta": {"documents": doc_titles, "language": language, "source_chars": used_chars},
        }

    if tool in {"short_questions", "long_questions"}:
        length = "one or two paragraphs" if tool == "long_questions" else "2-3 sentences"
        prompt = f"""Create {request.count} {tool.replace('_', ' ')} with model answers from the documents.

Rules:
- Difficulty: {request.difficulty}.
- Each answer should be {length}, accurate and grounded in the documents.
- Number them logically, from easier to harder.
- Do not ask questions whose answers are not in the source.

Return JSON:
{{"questions":[{{"question":"...","answer":"..."}}]}}

{common}
"""
        data = ai.chat_json(
            [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
            temperature=0.4,
            max_tokens=3200,
        )
        payload = normalize_payload(tool, data)
        return {
            "tool": tool,
            "payload": payload,
            "markdown": generate_markdown(tool, payload),
            "title": f"{TOOL_LABELS[tool]} · {doc_titles}"[:180],
            "meta": {"documents": doc_titles, "language": language, "source_chars": used_chars},
        }

    if tool == "flashcards":
        prompt = f"""Create {request.count} study flashcards from the documents.

Rules:
- Front: a single term, question or prompt (under 18 words).
- Back: a clear answer or definition (under 55 words).
- Cover the most important concepts; avoid duplicates.
- Difficulty: {request.difficulty}.

Return JSON:
{{"cards":[{{"front":"...","back":"..."}}]}}

{common}
"""
        data = ai.chat_json(
            [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
            temperature=0.4,
            max_tokens=2400,
        )
        payload = normalize_payload(tool, data)
        return {
            "tool": tool,
            "payload": payload,
            "markdown": generate_markdown(tool, payload),
            "title": f"Flashcards · {doc_titles}"[:180],
            "meta": {"documents": doc_titles, "language": language, "source_chars": used_chars},
        }

    if tool == "mindmap":
        prompt = f"""Create a hierarchical mind map of the documents.

Rules:
- Root: the main subject (under 8 words).
- 4-7 branches (major themes).
- Each branch has 2-6 short child points.
- Use the source's own terminology. No outside facts.

Return JSON:
{{"root":"...","branches":[{{"title":"...","children":["...","..."]}}]}}

{common}
"""
        data = ai.chat_json(
            [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
            temperature=0.35,
            max_tokens=2400,
        )
        payload = normalize_payload(tool, data)
        return {
            "tool": tool,
            "payload": payload,
            "markdown": generate_markdown(tool, payload),
            "title": f"Mind map · {doc_titles}"[:180],
            "meta": {"documents": doc_titles, "language": language, "source_chars": used_chars},
        }

    raise ai.AIError("Unsupported study tool.")
