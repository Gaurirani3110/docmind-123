"""SmartPage engine: one-page summaries, complete-fit documents and reports.

Output is generated twice: a Word file (editable) and a PDF (fixed layout).
For one-page modes the PDF is rendered at decreasing font sizes until it fits,
which means the preview is based on the real output rather than a guess.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from pathlib import Path

from pypdf import PdfReader
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_LEFT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (
    HRFlowable,
    KeepTogether,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
)

from .. import schemas
from ..config import settings
from ..models import Document
from . import ai
from .docx_io import DocxBuilder
from .extract import ExtractionResult, count_words
from .rag import STOPWORDS, tokenize

CUE_WORDS = {
    "important", "key", "significant", "conclusion", "therefore", "result",
    "finding", "objective", "summary", "critical", "essential", "recommend",
    "must", "should", "goal", "challenge", "solution", "impact", "benefit",
    "risk", "growth", "increase", "decrease", "study", "research",
}


@dataclass
class SmartResult:
    blocks: list[dict]
    engine: str
    notes: list[str] = field(default_factory=list)
    fit: bool = True
    fit_message: str = ""
    page_count: int = 1
    font_size_used: float = 10.5
    word_count: int = 0
    meta: dict = field(default_factory=dict)


# ------------------------------------------------------------------ utils
def _clip(text: str, limit: int = 4000) -> str:
    return text[:limit]


def _clean(text: str) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"`([^`]+)`", r"\1", text)
    return text


def _sentences(text: str) -> list[str]:
    text = re.sub(r"\s+", " ", text or "").strip()
    if not text:
        return []
    parts = re.split(r"(?<=[.!?])\s+(?=[A-Z0-9\"'(])", text)
    if len(parts) == 1:
        parts = re.split(r"(?<=[.!?])\s+", text)
    return [_clean(p) for p in parts if _clean(p)]


def _similarity(a: str, b: str) -> float:
    tokens_a = set(tokenize(a))
    tokens_b = set(tokenize(b))
    if not tokens_a or not tokens_b:
        return 0.0
    return len(tokens_a & tokens_b) / len(tokens_a | tokens_b)


def _document_title(document: Document, result: ExtractionResult) -> str:
    for block in result.blocks:
        if block.type == "title" and 3 < len(block.text) <= 140:
            return _clean(block.text)
    fallback = Path(document.original_filename).stem.replace("_", " ").replace("-", " ").strip()
    return fallback.title() if fallback else document.title


def _heading_sections(result: ExtractionResult) -> list[dict]:
    """Group extraction blocks into heading + content sections."""
    sections: list[dict] = []
    current = {"heading": "", "level": 1, "texts": [], "page": 1}
    for block in result.blocks:
        text = _clean(block.text)
        if not text:
            continue
        if block.type == "title":
            # The title is rendered separately; avoid treating it as a section.
            if current["texts"]:
                sections.append(current)
                current = {"heading": "", "level": 1, "texts": [], "page": 1}
            continue
        if block.type in {"heading", "subheading"}:
            if current["texts"] or current["heading"]:
                sections.append(current)
            current = {
                "heading": text,
                "level": max(1, block.level),
                "texts": [],
                "page": block.page,
            }
        else:
            if not current["texts"]:
                current["page"] = block.page
            current["texts"].append(text)
    if current["texts"] or current["heading"]:
        sections.append(current)
    return [s for s in sections if s["heading"] or s["texts"]]


def _score_sentences(sections: list[dict]) -> list[dict]:
    all_sentences: list[dict] = []
    freq: dict[str, int] = {}
    for section in sections:
        for text in section["texts"]:
            for sentence in _sentences(text):
                for token in tokenize(sentence):
                    freq[token] = freq.get(token, 0) + 1
    max_freq = max(freq.values(), default=1)

    order = 0
    for section in sections:
        for text in section["texts"]:
            for sentence in _sentences(text):
                tokens = tokenize(sentence)
                if not tokens:
                    continue
                keyword_score = sum(freq.get(t, 0) / max_freq for t in set(tokens)) / (
                    len(set(tokens)) ** 0.65
                )
                cue = sum(0.35 for word in tokens if word.lower() in CUE_WORDS)
                length_score = 1.0 if 60 <= len(sentence) <= 260 else 0.65
                position = 0.6 if order < 2 else 0.15 if order < 6 else 0.0
                heading_bonus = 0.25 if section["heading"] else 0.0
                all_sentences.append(
                    {
                        "text": sentence,
                        "heading": section["heading"],
                        "level": section["level"],
                        "page": section["page"],
                        "score": keyword_score + cue + length_score + position + heading_bonus,
                        "order": order,
                    }
                )
                order += 1
    return all_sentences


def _pick_diverse(
    ranked: list[dict],
    *,
    word_budget: int,
    max_sentences: int,
    min_words: int = 0,
) -> list[dict]:
    picked: list[dict] = []
    words = 0
    for item in ranked:
        if len(picked) >= max_sentences:
            break
        if any(_similarity(item["text"], existing["text"]) > 0.72 for existing in picked):
            continue
        length = len(item["text"].split())
        if words + length > word_budget * 1.08 and picked and words >= min_words:
            continue
        picked.append(item)
        words += length
        if words >= word_budget:
            break
    return sorted(picked, key=lambda item: item["order"])


def _local_summary(
    document: Document, result: ExtractionResult, options: schemas.SmartPageOptions
) -> tuple[list[dict], list[str]]:
    title = options.title_override or _document_title(document, result)
    sections = _heading_sections(result)
    ranked = sorted(_score_sentences(sections), key=lambda item: item["score"], reverse=True)
    if not ranked:
        return (
            [
                {"type": "title", "text": title, "level": 1},
                {"type": "paragraph", "text": result.text[:1200], "level": 1},
            ],
            ["Document contained very little prose; original text was formatted directly."],
        )

    summary = _pick_diverse(
        ranked, word_budget=360, max_sentences=14, min_words=220
    )

    # Group selected sentences back under their original headings.
    grouped: dict[str, dict] = {}
    order: list[str] = []
    for item in summary:
        key = item["heading"] or "Overview"
        if key not in grouped:
            grouped[key] = {"heading": key, "level": item["level"], "items": []}
            order.append(key)
        grouped[key]["items"].append(item)

    blocks: list[dict] = []
    if options.include_title:
        blocks.append({"type": "title", "text": title, "level": 1})
        blocks.append(
            {
                "type": "meta",
                "text": f"Smart summary · {result.page_count} source page"
                + ("s" if result.page_count != 1 else "")
                + f" · {result.word_count:,} words condensed",
                "level": 1,
            }
        )

    key_items = summary[:4]
    if key_items:
        blocks.append({"type": "heading", "text": "Key takeaways", "level": 1})
        for item in key_items:
            blocks.append({"type": "bullet", "text": item["text"], "level": 1})

    for key in order:
        group = grouped[key]
        section_heading = group["heading"]
        if section_heading.lower() in {"key takeaways", "overview"} and key == "Overview":
            section_heading = "Summary"
        blocks.append({"type": "heading", "text": section_heading, "level": 2})
        for item in group["items"]:
            blocks.append({"type": "bullet", "text": item["text"], "level": 1})

    if options.include_source:
        blocks.append(
            {
                "type": "meta",
                "text": f"Source: {document.original_filename} · Generated by DocMind SmartPage",
                "level": 1,
            }
        )
    notes = ["This is a local extractive draft. Connect an AI provider for sharper, abstractive summaries."]
    return blocks, notes


def _local_report(
    document: Document, result: ExtractionResult, options: schemas.SmartPageOptions
) -> tuple[list[dict], list[str]]:
    title = options.title_override or _document_title(document, result)
    sections = _heading_sections(result)
    ranked = sorted(_score_sentences(sections), key=lambda item: item["score"], reverse=True)
    if not ranked:
        ranked = [
            {
                "text": result.text[:900],
                "heading": "Overview",
                "level": 1,
                "page": 1,
                "score": 1,
                "order": 0,
            }
        ]
    executive = _pick_diverse(ranked, word_budget=110, max_sentences=3, min_words=60)
    findings = _pick_diverse(ranked[:18], word_budget=140, max_sentences=5)
    blocks: list[dict] = []
    if options.include_title:
        blocks.append({"type": "title", "text": title, "level": 1})
        blocks.append(
            {
                "type": "meta",
                "text": f"Professional report · Prepared from {document.original_filename} · "
                f"{result.page_count} pages · {result.word_count:,} words",
                "level": 1,
            }
        )
    blocks.append({"type": "heading", "text": "Executive summary", "level": 1})
    blocks.append({"type": "paragraph", "text": " ".join(i["text"] for i in executive), "level": 1})
    blocks.append({"type": "heading", "text": "Key findings", "level": 1})
    for item in findings:
        blocks.append({"type": "bullet", "text": item["text"], "level": 1})

    seen_headings: set[str] = set()
    section_groups: dict[str, list[dict]] = {}
    order: list[str] = []
    for item in sorted(ranked, key=lambda i: i["order"]):
        heading = item["heading"] or "Additional details"
        if len(heading.split()) > 14:
            heading = "Additional details"
        if heading not in section_groups:
            section_groups[heading] = []
            order.append(heading)
        section_groups[heading].append(item)
    for heading in order[:7]:
        normalized = heading.lower()
        if normalized in seen_headings:
            continue
        seen_headings.add(normalized)
        if normalized in {"executive summary", "key findings"}:
            continue
        selected = _pick_diverse(
            sorted(section_groups[heading], key=lambda i: i["score"], reverse=True),
            word_budget=90,
            max_sentences=3,
        )
        if not selected:
            continue
        blocks.append({"type": "heading", "text": heading, "level": 2})
        for item in selected:
            blocks.append({"type": "bullet", "text": item["text"], "level": 1})

    if options.include_source:
        blocks.append({"type": "divider", "text": "", "level": 1})
        blocks.append(
            {
                "type": "meta",
                "text": f"Source document: {document.original_filename} · Generated by DocMind SmartPage",
                "level": 1,
            }
        )
    notes = ["This is a locally structured report. Connect an AI provider for a fully written narrative."]
    return blocks, notes


def _complete_blocks(
    document: Document, result: ExtractionResult, options: schemas.SmartPageOptions
) -> tuple[list[dict], list[str]]:
    """Preserve every extracted block, merging only where necessary for the editor cap."""
    blocks: list[dict] = []
    if options.include_title:
        blocks.append(
            {"type": "title", "text": options.title_override or _document_title(document, result), "level": 1}
        )
    first_title = next((b for b in result.blocks if b.type == "title"), None)
    for block in result.blocks:
        if block is first_title and options.include_title:
            continue
        block_type = block.type if block.type in {
            "title", "subtitle", "heading", "subheading", "paragraph", "bullet", "quote"
        } else "paragraph"
        text = _clean(block.text)
        if not text:
            continue
        blocks.append({"type": block_type, "text": text, "level": block.level})

    # Merge consecutive paragraphs if the editor would exceed the API block cap.
    def merge(blocks_in: list[dict], threshold: int) -> list[dict]:
        merged: list[dict] = []
        for block in blocks_in:
            if (
                merged
                and block["type"] == "paragraph"
                and merged[-1]["type"] == "paragraph"
                and len(merged[-1]["text"]) + len(block["text"]) < threshold
            ):
                merged[-1]["text"] += "\n\n" + block["text"]
            else:
                merged.append(block)
        return merged

    if len(blocks) > 235:
        blocks = merge(blocks, 1400)
    if len(blocks) > 235:
        blocks = merge(blocks, 4000)
    if options.include_source:
        blocks.append(
            {
                "type": "meta",
                "text": f"Source: {document.original_filename} · All extracted information preserved",
                "level": 1,
            }
        )
    notes = [
        "Complete Information Fit keeps the original text. Font size is automatically reduced to fit; "
        "if legibility would suffer, DocMind recommends the two-page version."
    ]
    return blocks, notes


# ------------------------------------------------------------------- AI
def _ai_summary(
    document: Document, result: ExtractionResult, options: schemas.SmartPageOptions
) -> tuple[list[dict], str]:
    language = "Hindi (Devanagari)" if options.language == "hi" else "English"
    system = (
        "You are DocMind's document editor. You produce compact, accurate one-page "
        "document briefs. Never invent facts. Keep numbers, names and dates exactly as "
        "they appear. Reply with strict JSON only."
    )
    prompt = f"""Create a SmartPage one-page summary of the document below.

Rules:
- Output language: {language}.
- Maximum 380 words in total.
- Remove repetition and filler, but retain every important concept, number and decision.
- Use 3-6 groups. Each group has a short heading and 2-4 concise bullet points.
- Key takeaways: 3-5 bullets, each under 22 words.
- Title must be specific, not "Summary".

Return JSON with this shape:
{{"title": "...", "subtitle": "...", "key_takeaways": ["..."], "sections": [{{"heading": "...", "points": ["..."]}}]}}

DOCUMENT TITLE: {document.title}
DOCUMENT:
{_clip(result.text, 48000)}
"""
    data = ai.chat_json(
        [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
        max_tokens=2200,
    )
    if not isinstance(data, dict):
        raise ai.AIError("Unexpected summary format.")
    blocks: list[dict] = []
    if options.include_title:
        blocks.append(
            {"type": "title", "text": _clean(str(data.get("title") or options.title_override or document.title))[:200], "level": 1}
        )
        subtitle = _clean(str(data.get("subtitle") or ""))[:240]
        meta = f"AI-assisted summary · {result.page_count} pages · {result.word_count:,} words condensed"
        blocks.append({"type": "meta", "text": (subtitle + " · " if subtitle else "") + meta, "level": 1})
    takeaways = data.get("key_takeaways") or []
    if isinstance(takeaways, list) and takeaways:
        blocks.append({"type": "heading", "text": "Key takeaways", "level": 1})
        for item in takeaways[:6]:
            text = _clean(str(item))
            if text:
                blocks.append({"type": "bullet", "text": text, "level": 1})
    sections = data.get("sections") or []
    if not isinstance(sections, list):
        sections = []
    for section in sections[:7]:
        if not isinstance(section, dict):
            continue
        heading = _clean(str(section.get("heading") or "Details"))
        points = section.get("points") or []
        if not isinstance(points, list):
            continue
        clean_points = [_clean(str(point)) for point in points if _clean(str(point))]
        if not clean_points:
            continue
        blocks.append({"type": "heading", "text": heading[:120], "level": 2})
        for point in clean_points[:5]:
            blocks.append({"type": "bullet", "text": point[:600], "level": 1})
    if options.include_source:
        blocks.append(
            {
                "type": "meta",
                "text": f"Source: {document.original_filename} · Generated by DocMind AI",
                "level": 1,
            }
        )
    if len(blocks) <= 2:
        raise ai.AIError("The AI returned an empty summary.")
    return blocks, "ai"


def _ai_report(
    document: Document, result: ExtractionResult, options: schemas.SmartPageOptions
) -> tuple[list[dict], str]:
    language = "Hindi (Devanagari)" if options.language == "hi" else "English"
    system = (
        "You are a senior analyst writing a polished one-page professional report. "
        "Be factual and concise. Never invent details. Reply with strict JSON only."
    )
    prompt = f"""Write a professional one-page report based ONLY on the document below.

Rules:
- Output language: {language}.
- Maximum 480 words.
- Executive summary: 2-3 sentences.
- Key findings: 4-6 full but concise findings.
- 2-5 body sections with a short paragraph and up to 3 bullets if useful.
- Finish with a one-sentence conclusion in the "conclusion" field.
- Preserve names, numbers, dates and decisions accurately.

Return JSON:
{{"title": "...", "subtitle": "...", "executive_summary": "...", "key_findings": ["..."], "sections": [{{"heading": "...", "paragraph": "...", "bullets": ["..."]}}], "conclusion": "..."}}

DOCUMENT TITLE: {document.title}
DOCUMENT:
{_clip(result.text, 48000)}
"""
    data = ai.chat_json(
        [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
        max_tokens=2600,
    )
    if not isinstance(data, dict):
        raise ai.AIError("Unexpected report format.")
    blocks: list[dict] = []
    if options.include_title:
        blocks.append(
            {"type": "title", "text": _clean(str(data.get("title") or options.title_override or document.title))[:200], "level": 1}
        )
        subtitle = _clean(str(data.get("subtitle") or ""))[:240]
        meta = f"Professional report · {result.page_count} pages · {result.word_count:,} words"
        blocks.append({"type": "meta", "text": (subtitle + " · " if subtitle else "") + meta, "level": 1})
    blocks.append({"type": "heading", "text": "Executive summary", "level": 1})
    summary = _clean(str(data.get("executive_summary") or ""))
    if summary:
        blocks.append({"type": "paragraph", "text": summary[:1400], "level": 1})
    findings = data.get("key_findings") or []
    if isinstance(findings, list) and findings:
        blocks.append({"type": "heading", "text": "Key findings", "level": 1})
        for item in findings[:8]:
            text = _clean(str(item))
            if text:
                blocks.append({"type": "key", "text": text[:600], "level": 1})
    sections = data.get("sections") or []
    if isinstance(sections, list):
        for section in sections[:6]:
            if not isinstance(section, dict):
                continue
            heading = _clean(str(section.get("heading") or "Details"))
            paragraph = _clean(str(section.get("paragraph") or ""))
            bullets = section.get("bullets") or []
            if not paragraph and not bullets:
                continue
            blocks.append({"type": "heading", "text": heading[:120], "level": 2})
            if paragraph:
                blocks.append({"type": "paragraph", "text": paragraph[:1600], "level": 1})
            if isinstance(bullets, list):
                for bullet in bullets[:4]:
                    text = _clean(str(bullet))
                    if text:
                        blocks.append({"type": "bullet", "text": text[:500], "level": 1})
    conclusion = _clean(str(data.get("conclusion") or ""))
    if conclusion:
        blocks.append({"type": "heading", "text": "Conclusion", "level": 1})
        blocks.append({"type": "paragraph", "text": conclusion[:1200], "level": 1})
    if options.include_source:
        blocks.append(
            {
                "type": "meta",
                "text": f"Source: {document.original_filename} · Generated by DocMind AI",
                "level": 1,
            }
        )
    return blocks, "ai"


def build_blocks(
    document: Document,
    result: ExtractionResult,
    options: schemas.SmartPageOptions,
) -> tuple[list[dict], str, list[str]]:
    notes: list[str] = []
    if options.mode == "complete":
        blocks, local_notes = _complete_blocks(document, result, options)
        return blocks, "layout", local_notes
    try:
        if not settings.ai_configured:
            raise ai.AIUnavailable("AI is not configured")
        if options.mode == "summary":
            blocks, engine = _ai_summary(document, result, options)
        else:
            blocks, engine = _ai_report(document, result, options)
        return blocks, engine, ["Content written by your configured AI model."]
    except (ai.AIUnavailable, ai.AIError) as exc:
        if isinstance(exc, ai.AIError):
            notes.append(f"AI provider error, used local mode: {exc}")
        if options.mode == "summary":
            blocks, local_notes = _local_summary(document, result, options)
        else:
            blocks, local_notes = _local_report(document, result, options)
        notes.extend(local_notes)
        return blocks, "local", notes


# --------------------------------------------------------------- fonts
_FONT_CACHE: dict[str, tuple[str, str, str]] = {}

_FONT_FAMILIES = {
    "Calibri": ("calibri.ttf", "calibrib.ttf", "calibrii.ttf"),
    "Georgia": ("georgia.ttf", "georgiab.ttf", "georgiai.ttf"),
    "Arial": ("arial.ttf", "arialbd.ttf", "ariali.ttf"),
    "Times New Roman": ("times.ttf", "timesbd.ttf", "timesi.ttf"),
    "Segoe UI": ("segoeui.ttf", "segoeuib.ttf", "segoeuii.ttf"),
    "Cambria": ("cambriab.ttf", "cambriab.ttf", "cambriai.ttf"),
}

_FONT_DIRS = [
    Path(r"C:\Windows\Fonts"),
    Path("/usr/share/fonts/truetype"),
    Path("/System/Library/Fonts"),
]


def _find_font(filename: str) -> Path | None:
    for directory in _FONT_DIRS:
        candidate = directory / filename
        if candidate.exists():
            return candidate
        # A few Linux distributions nest fonts in sub-folders.
        if directory.exists():
            matches = list(directory.rglob(filename))
            if matches:
                return matches[0]
    return None


def _register_family(
    family: str, regular: Path, bold: Path | None = None, italic: Path | None = None
) -> tuple[str, str, str] | None:
    cache_key = f"{family}:{regular}"
    if cache_key in _FONT_CACHE:
        return _FONT_CACHE[cache_key]
    try:
        reg_name = f"DM_{family.replace(' ', '')}"
        pdfmetrics.registerFont(TTFont(reg_name, str(regular)))
        bold_name = reg_name
        italic_name = reg_name
        if bold and bold.exists():
            bold_name = reg_name + "B"
            pdfmetrics.registerFont(TTFont(bold_name, str(bold)))
        if italic and italic.exists():
            italic_name = reg_name + "I"
            pdfmetrics.registerFont(TTFont(italic_name, str(italic)))
        pdfmetrics.registerFontFamily(
            reg_name, normal=reg_name, bold=bold_name, italic=italic_name, boldItalic=bold_name
        )
        result = (reg_name, bold_name, italic_name)
        _FONT_CACHE[cache_key] = result
        return result
    except Exception:  # noqa: BLE001 - font files vary wildly
        return None


def _font_names(font_family: str, text: str) -> tuple[str, str, str]:
    has_devanagari = bool(re.search(r"[\u0900-\u097F]", text))
    if has_devanagari:
        nirmala = _find_font("Nirmala.ttc")
        if nirmala:
            try:
                pdfmetrics.registerFont(TTFont("DM_Nirmala", str(nirmala), subfontIndex=0))
                pdfmetrics.registerFontFamily(
                    "DM_Nirmala", normal="DM_Nirmala", bold="DM_Nirmala",
                    italic="DM_Nirmala", boldItalic="DM_Nirmala",
                )
                return ("DM_Nirmala", "DM_Nirmala", "DM_Nirmala")
            except Exception:  # noqa: BLE001
                pass
        for candidate in ("NotoSansDevanagari-Regular.ttf", "mangal.ttf"):
            path = _find_font(candidate)
            if path:
                registered = _register_family("Devanagari", path)
                if registered:
                    return registered
    spec = _FONT_FAMILIES.get(font_family)
    if spec:
        regular = _find_font(spec[0])
        bold = _find_font(spec[1])
        italic = _find_font(spec[2])
        if regular:
            registered = _register_family(font_family, regular, bold, italic)
            if registered:
                return registered
    fallback = _find_font("arial.ttf") or _find_font("DejaVuSans.ttf")
    if fallback:
        registered = _register_family("Fallback", fallback, _find_font("arialbd.ttf"))
        if registered:
            return registered
    return ("Helvetica", "Helvetica-Bold", "Helvetica-Oblique")


# ------------------------------------------------------------------ PDF
def _inline_markup(text: str, accent: str = "") -> str:
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text)
    text = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"<i>\1</i>", text)
    if accent:
        text = re.sub(
            r"\b(important|key|critical|note)\b",
            lambda m: f'<font color="{accent}"><b>{m.group(1)}</b></font>',
            text,
            flags=re.IGNORECASE,
        )
    return text


def _pdf_styles(fonts: tuple[str, str, str], base: float, accent: str):
    regular, bold, italic = fonts
    accent_color = colors.HexColor(accent)
    ink = colors.HexColor("#111827")
    muted = colors.HexColor("#6b7280")
    return {
        "title": ParagraphStyle(
            "DMTitle",
            fontName=bold,
            fontSize=base * 1.85,
            leading=base * 2.2,
            textColor=ink,
            spaceAfter=base * 0.35,
            alignment=TA_LEFT,
        ),
        "subtitle": ParagraphStyle(
            "DMSubtitle",
            fontName=regular,
            fontSize=base * 1.06,
            leading=base * 1.4,
            textColor=muted,
            spaceAfter=base * 0.25,
        ),
        "meta": ParagraphStyle(
            "DMMeta",
            fontName=italic,
            fontSize=max(6.6, base * 0.76),
            leading=base * 1.08,
            textColor=muted,
            spaceBefore=base * 0.2,
            spaceAfter=base * 0.4,
        ),
        "heading": ParagraphStyle(
            "DMHeading",
            fontName=bold,
            fontSize=base * 1.24,
            leading=base * 1.5,
            textColor=accent_color,
            spaceBefore=base * 0.85,
            spaceAfter=base * 0.28,
        ),
        "subheading": ParagraphStyle(
            "DMSubheading",
            fontName=bold,
            fontSize=base * 1.08,
            leading=base * 1.35,
            textColor=ink,
            spaceBefore=base * 0.55,
            spaceAfter=base * 0.18,
        ),
        "paragraph": ParagraphStyle(
            "DMParagraph",
            fontName=regular,
            fontSize=base,
            leading=base * 1.32,
            textColor=ink,
            spaceAfter=base * 0.42,
        ),
        "bullet": ParagraphStyle(
            "DMBullet",
            fontName=regular,
            fontSize=base,
            leading=base * 1.3,
            textColor=ink,
            leftIndent=12,
            bulletIndent=2,
            spaceAfter=base * 0.28,
        ),
        "key": ParagraphStyle(
            "DMKey",
            fontName=regular,
            fontSize=base,
            leading=base * 1.32,
            textColor=ink,
            backColor=colors.HexColor(accent + "12") if len(accent) == 7 else colors.HexColor("#eef2ff"),
            borderPadding=(5, 7, 5, 7),
            spaceAfter=base * 0.35,
        ),
        "quote": ParagraphStyle(
            "DMQuote",
            fontName=italic,
            fontSize=base,
            leading=base * 1.32,
            textColor=colors.HexColor("#374151"),
            leftIndent=14,
            borderPadding=(4, 6, 4, 6),
            spaceAfter=base * 0.35,
        ),
    }


def _pdf_footer(canvas, doc, *, accent: str, source: str):
    canvas.saveState()
    width, _height = A4
    canvas.setStrokeColor(colors.HexColor("#e5e7eb"))
    canvas.setLineWidth(0.5)
    canvas.line(16 * mm, 12 * mm, width - 16 * mm, 12 * mm)
    canvas.setFont("Helvetica", 7)
    canvas.setFillColor(colors.HexColor("#9ca3af"))
    canvas.drawString(16 * mm, 8 * mm, f"DocMind · {source}"[:110])
    canvas.drawRightString(width - 16 * mm, 8 * mm, f"Page {doc.page}")
    canvas.setFillColor(colors.HexColor(accent))
    canvas.rect(16 * mm, 8 * mm - 0.5, 14, 1.4, stroke=0, fill=1)
    canvas.restoreState()


def render_pdf(
    blocks: list[dict],
    options: schemas.SmartPageOptions,
    path: Path,
    *,
    font_size: float,
    source_name: str,
) -> int:
    fonts = _font_names(options.font_family, "\n".join(b.get("text", "") for b in blocks))
    styles = _pdf_styles(fonts, font_size, options.accent)
    side = options.margin_mm * mm
    doc = SimpleDocTemplate(
        str(path),
        pagesize=A4,
        leftMargin=side,
        rightMargin=side,
        topMargin=side,
        bottomMargin=side + 5 * mm,
        title=(blocks[0].get("text") if blocks and blocks[0]["type"] == "title" else "DocMind document"),
        author="DocMind",
    )
    story = []
    for block in blocks:
        block_type = block.get("type", "paragraph")
        text = _clean(block.get("text", ""))
        if block_type == "divider":
            story.append(Spacer(1, 4))
            story.append(
                HRFlowable(
                    width="100%",
                    thickness=0.7,
                    color=colors.HexColor("#e5e7eb"),
                    spaceBefore=2,
                    spaceAfter=8,
                )
            )
            continue
        if not text:
            continue
        if block_type == "title":
            story.append(Paragraph(_inline_markup(text), styles["title"]))
        elif block_type in {"subtitle"}:
            story.append(Paragraph(_inline_markup(text), styles["subtitle"]))
        elif block_type == "meta":
            story.append(Paragraph(_inline_markup(text), styles["meta"]))
        elif block_type == "heading":
            story.append(
                KeepTogether(
                    [
                        Paragraph(_inline_markup(text), styles["heading"]),
                    ]
                )
            )
        elif block_type == "subheading":
            story.append(Paragraph(_inline_markup(text), styles["subheading"]))
        elif block_type == "bullet":
            story.append(Paragraph(_inline_markup(text), styles["bullet"], bulletText="•"))
        elif block_type == "key":
            story.append(Paragraph(_inline_markup(text), styles["key"]))
        elif block_type == "quote":
            story.append(Paragraph(_inline_markup(text), styles["quote"]))
        else:
            story.append(Paragraph(_inline_markup(text), styles["paragraph"]))
    if not story:
        story = [Paragraph("No content", styles["paragraph"])]

    source = source_name[:100]
    doc.build(
        story,
        onFirstPage=lambda canvas, template: _pdf_footer(
            canvas, template, accent=options.accent, source=source
        ),
        onLaterPages=lambda canvas, template: _pdf_footer(
            canvas, template, accent=options.accent, source=source
        ),
    )
    try:
        return len(PdfReader(str(path)).pages)
    except Exception:  # noqa: BLE001
        return 1


def _pdf_page_count(path: Path) -> int:
    try:
        return len(PdfReader(str(path)).pages)
    except Exception:  # noqa: BLE001
        return 1


# ----------------------------------------------------------------- DOCX
def render_docx(
    blocks: list[dict],
    options: schemas.SmartPageOptions,
    path: Path,
    *,
    font_size: float,
    source_name: str,
) -> None:
    text_all = "\n".join(block.get("text", "") for block in blocks)
    has_devanagari = bool(re.search(r"[\u0900-\u097F]", text_all))
    font_family = "Nirmala UI" if has_devanagari else options.font_family
    builder = DocxBuilder(
        font_family=font_family,
        base_size=font_size,
        margin_mm=options.margin_mm,
        accent=options.accent,
        footer_source=source_name,
    )
    for block in blocks:
        block_type = block.get("type", "paragraph")
        text = block.get("text", "").strip()
        if block_type == "divider":
            builder.add_divider()
            continue
        if not text:
            continue
        if block_type == "title":
            builder.add_title(text)
        elif block_type == "subtitle":
            builder.add_subtitle(text)
        elif block_type == "meta":
            builder.add_meta(text)
        elif block_type == "heading":
            builder.add_heading(text, level=1)
        elif block_type == "subheading":
            builder.add_heading(text, level=2)
        elif block_type == "bullet":
            builder.add_bullet(text)
        elif block_type == "key":
            builder.add_key(text)
        elif block_type == "quote":
            builder.add_quote(text)
        else:
            builder.add_paragraph(text)
    builder.save(path, title=blocks[0].get("text") if blocks else "DocMind document")


# ------------------------------------------------------------- generate
def _fit_and_render(
    blocks: list[dict],
    options: schemas.SmartPageOptions,
    pdf_path: Path,
    docx_path: Path,
    source_name: str,
) -> tuple[bool, str, int, float]:
    max_pages = 2 if (options.mode == "complete" and options.allow_two_pages) else 1
    candidates: list[float] = []
    size = options.font_size
    while size >= 7:
        candidates.append(round(size, 2))
        size -= 0.5
    if not candidates:
        candidates = [7.0]

    chosen = candidates[-1]
    last_pages = 1
    fit = False
    for candidate in candidates:
        render_pdf(
            blocks, options, pdf_path, font_size=candidate, source_name=source_name
        )
        pages = _pdf_page_count(pdf_path)
        last_pages = pages
        chosen = candidate
        if pages <= max_pages:
            fit = True
            break

    if fit:
        message = (
            "All content fits legibly on one page."
            if last_pages == 1
            else "All content is preserved across two pages."
        )
    else:
        if options.mode == "complete":
            message = (
                f"Everything is preserved, but even at 7 pt it needs {last_pages} pages. "
                "Choose the two-page version (or delete optional sections) for comfortable reading."
            )
        else:
            message = (
                f"Generated content needs {last_pages} pages at the smallest legible size. "
                "Try a shorter source excerpt or choose Complete Fit with two pages."
            )

    # Final render at the chosen size (the loop's last render may already match).
    render_pdf(blocks, options, pdf_path, font_size=chosen, source_name=source_name)
    render_docx(
        blocks, options, docx_path, font_size=chosen, source_name=source_name
    )
    return fit, message, last_pages, chosen


def build(
    document: Document,
    result: ExtractionResult,
    options: schemas.SmartPageOptions,
    pdf_path: Path,
    docx_path: Path,
) -> SmartResult:
    blocks, engine, notes = build_blocks(document, result, options)
    clean_blocks = []
    for block in blocks:
        text = _clean(block.get("text", ""))
        if not text and block.get("type") != "divider":
            continue
        clean_blocks.append(
            {
                "type": block.get("type", "paragraph"),
                "text": text,
                "level": int(block.get("level", 1)),
            }
        )
    source_name = document.original_filename
    fit, message, pages, font_used = _fit_and_render(
        clean_blocks, options, pdf_path, docx_path, source_name
    )
    words = sum(count_words(block["text"]) for block in clean_blocks)
    compression = 0.0
    if result.word_count and options.mode != "complete":
        compression = max(0.0, min(100.0, 100 - (words / result.word_count * 100)))
    return SmartResult(
        blocks=clean_blocks,
        engine=engine,
        notes=notes,
        fit=fit,
        fit_message=message,
        page_count=pages,
        font_size_used=font_used,
        word_count=words,
        meta={
            "source_words": result.word_count,
            "source_pages": result.page_count,
            "compression_percent": round(compression, 1),
            "reading_minutes": max(1, math.ceil(words / 200)),
            "mode": options.mode,
            "font_size_used": font_used,
            "font_size_requested": options.font_size,
            "page_count": pages,
            "fit": fit,
        },
    )


def render_blocks_only(
    document: Document,
    blocks: list[dict],
    options: schemas.SmartPageOptions,
    pdf_path: Path,
    docx_path: Path,
    source_words: int = 0,
) -> SmartResult:
    source = document.original_filename
    fit, message, pages, font_used = _fit_and_render(
        blocks, options, pdf_path, docx_path, source
    )
    words = sum(count_words(block.get("text", "")) for block in blocks)
    return SmartResult(
        blocks=blocks,
        engine="edited",
        notes=["Your edits were converted into fresh Word and PDF files."],
        fit=fit,
        fit_message=message,
        page_count=pages,
        font_size_used=font_used,
        word_count=words,
        meta={
            "source_words": source_words,
            "mode": options.mode,
            "font_size_used": font_used,
            "font_size_requested": options.font_size,
            "page_count": pages,
            "fit": fit,
            "edited": True,
        },
    )
