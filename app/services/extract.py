"""Text extraction for Word, PDF, Markdown and plain-text documents.

The module is deliberately dependency-light. PyMuPDF and Tesseract are used
when available; otherwise PyMuPDF's pure-python sibling (pypdf) is used.
"""
from __future__ import annotations

import io
import re
import shutil
import subprocess
import tempfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from ..config import settings
from .docx_io import DocxParagraph, DocxTable, read_docx

ALLOWED_EXTENSIONS = {".pdf", ".docx", ".doc", ".txt", ".md"}
OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


class ExtractionError(Exception):
    """Raised when a document cannot be read or is unsupported."""


@dataclass
class Block:
    type: str = "paragraph"  # title | heading | subheading | paragraph | bullet | quote
    text: str = ""
    level: int = 1
    page: int = 1


@dataclass
class ExtractionResult:
    text: str
    blocks: list[Block] = field(default_factory=list)
    pages: list[str] = field(default_factory=list)
    page_count: int = 1
    word_count: int = 0
    notes: list[str] = field(default_factory=list)


# ----------------------------------------------------------------- helpers
def safe_filename(filename: str) -> str:
    name = Path(filename).name
    name = re.sub(r"[^\w\s.\-()]+", "_", name, flags=re.UNICODE).strip(" ._")
    return (name or "document")[:180]


def detect_extension(filename: str) -> str:
    return Path(filename or "").suffix.lower()


def validate_upload(filename: str, content: bytes) -> tuple[str, str]:
    """Validate extension, magic bytes and size. Returns (extension, mime)."""
    ext = detect_extension(filename)
    if ext not in ALLOWED_EXTENSIONS:
        raise ExtractionError(
            "Unsupported file type. Upload PDF, DOCX, DOC, TXT or MD files."
        )
    if not content:
        raise ExtractionError("The uploaded file is empty.")
    if len(content) > settings.max_upload_mb * 1024 * 1024:
        raise ExtractionError(f"File is larger than {settings.max_upload_mb} MB.")

    if ext == ".pdf":
        if not content.lstrip()[:5].startswith(b"%PDF"):
            raise ExtractionError("This file is not a valid PDF.")
        mime = "application/pdf"
    elif ext in {".docx"}:
        if not zipfile.is_zipfile(io.BytesIO(content)):
            raise ExtractionError("This DOCX file appears to be corrupted.")
        mime = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    elif ext == ".doc":
        if not content.startswith(OLE_MAGIC):
            raise ExtractionError("This DOC file appears to be corrupted.")
        mime = "application/msword"
    elif ext == ".md":
        mime = "text/markdown"
    else:
        mime = "text/plain"
    return ext, mime


def count_words(text: str) -> int:
    return len(re.findall(r"\S+", text))


def find_libreoffice() -> str | None:
    """Locate LibreOffice across platforms for high-fidelity conversion."""
    if settings.libreoffice_path and Path(settings.libreoffice_path).exists():
        return settings.libreoffice_path
    for candidate in (
        r"C:\Program Files\LibreOffice\program\soffice.exe",
        r"C:\Program Files (x86)\LibreOffice\program\soffice.exe",
        "/usr/bin/soffice",
        "/usr/local/bin/soffice",
        "/Applications/LibreOffice.app/Contents/MacOS/soffice",
    ):
        if Path(candidate).exists():
            return candidate
    return shutil.which("soffice") or shutil.which("libreoffice")


def convert_with_libreoffice(
    source: Path, target: str, output_dir: Path | None = None
) -> Path:
    """Use a headless LibreOffice instance; raises ExtractionError on failure."""
    soffice = find_libreoffice()
    if not soffice:
        raise ExtractionError(
            "LibreOffice is required for this conversion. Install it from "
            "libreoffice.org and restart the server, or upload a DOCX file instead."
        )
    target_dir = output_dir or source.parent
    target_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="docmind-lo-") as profile:
        cmd = [
            soffice,
            "--headless",
            "--norestore",
            "--nolockcheck",
            f"-env:UserInstallation=file:///{Path(profile).as_posix()}",
            "--convert-to",
            target,
            "--outdir",
            str(target_dir),
            str(source),
        ]
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True, timeout=120, check=False
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ExtractionError(f"Document conversion failed: {exc}") from exc
    expected = target_dir / f"{source.stem}.{target.split(':')[0]}"
    if not expected.exists():
        detail = (proc.stderr or proc.stdout or "").strip()[:300]
        raise ExtractionError(
            "LibreOffice could not convert this file."
            + (f" Details: {detail}" if detail else "")
        )
    return expected


# ------------------------------------------------------------------- DOCX
def _block_from_paragraph(paragraph: DocxParagraph, index: int) -> Block:
    text = paragraph.text.strip()
    style = paragraph.style
    if style == "title":
        return Block("title", text, 1)
    if style == "heading":
        return Block("heading", text, max(1, paragraph.level or 2))
    if style == "subheading":
        return Block("subheading", text, 2)
    if style == "bullet":
        return Block("bullet", text, 1)
    if style == "number":
        return Block("bullet", text, 1)
    if style == "quote":
        return Block("quote", text, 1)
    if index == 0 and text and len(text) < 120 and not text.endswith("."):
        return Block("title", text, 1)
    return Block("paragraph", text, 1)


def extract_docx(path: Path) -> ExtractionResult:
    try:
        content = read_docx(path)
    except Exception as exc:  # noqa: BLE001 - surface a friendly error
        raise ExtractionError(f"Could not open the Word document: {exc}") from exc

    blocks: list[Block] = []
    pages: list[str] = []
    page_word_counter = 0
    page_number = 1

    def push(block: Block) -> None:
        nonlocal page_word_counter, page_number
        if not block.text:
            return
        if page_word_counter > 460:
            page_number += 1
            page_word_counter = 0
        block.page = page_number
        blocks.append(block)
        page_word_counter += count_words(block.text)
        while len(pages) < page_number:
            pages.append("")

    index = 0
    for item in content.items:
        if isinstance(item, DocxParagraph):
            if not item.text.strip():
                continue
            push(_block_from_paragraph(item, index))
            index += 1
        elif isinstance(item, DocxTable):
            for row in item.rows:
                cells = [re.sub(r"\s+", " ", cell).strip() for cell in row if cell.strip()]
                if cells:
                    push(Block("bullet", " · ".join(cells), 1))

    text_parts: list[str] = []
    for block in blocks:
        if block.type in {"title", "heading", "subheading"}:
            prefix = "#" * min(block.level + 1, 6) if block.type == "heading" else "#"
            text_parts.append(f"{prefix} {block.text}")
        elif block.type == "bullet":
            text_parts.append(f"- {block.text}")
        else:
            text_parts.append(block.text)
        while len(pages) < block.page:
            pages.append("")
        pages[block.page - 1] = (pages[block.page - 1] + "\n" + block.text).strip()

    text = "\n\n".join(part for part in text_parts if part).strip()
    if not text:
        raise ExtractionError("No readable text was found in this Word document.")
    if not pages:
        pages = [text]
    pages = [page for page in pages if page] or [text]
    word_count = count_words(text)
    actual_pages = max(len(pages), 1, (word_count + 499) // 500)
    notes: list[str] = []
    if content.image_count:
        notes.append(f"The document contains {content.image_count} image(s); text was extracted.")
    return ExtractionResult(
        text=text,
        blocks=blocks,
        pages=pages,
        page_count=actual_pages,
        word_count=word_count,
        notes=notes,
    )


# -------------------------------------------------------------------- PDF
def _normalise_pdf_text(raw: str) -> str:
    raw = raw.replace("\r", "\n").replace("\u00ad", "")
    raw = re.sub(r"[ \t]+", " ", raw)
    # Join hard-wrapped lines while keeping paragraph breaks.
    paragraphs: list[str] = []
    current: list[str] = []
    for line in raw.split("\n"):
        line = line.strip()
        if not line:
            if current:
                paragraphs.append(" ".join(current))
                current = []
            continue
        current.append(line)
    if current:
        paragraphs.append(" ".join(current))
    cleaned = [re.sub(r"\s+", " ", p).strip() for p in paragraphs]
    return "\n\n".join(p for p in cleaned if p)


def _pdf_blocks_from_page(text: str, page_number: int) -> list[Block]:
    normalized = _normalise_pdf_text(text)
    if not normalized:
        return []
    blocks: list[Block] = []
    chunks = [c.strip() for c in normalized.split("\n\n") if c.strip()]
    for idx, chunk in enumerate(chunks):
        if len(chunk) > 1800:
            sentences = re.split(r"(?<=[.!?])\s+", chunk)
            buf = ""
            for sentence in sentences:
                if len(buf) + len(sentence) > 1200 and buf:
                    blocks.append(Block("paragraph", buf.strip(), 1, page_number))
                    buf = ""
                buf += sentence + " "
            if buf.strip():
                blocks.append(Block("paragraph", buf.strip(), 1, page_number))
            continue
        is_heading = (
            len(chunk) < 95
            and not chunk.endswith((".", "!", "?", ";", ":"))
            and (chunk.isupper() or chunk.istitle() or len(chunk.split()) <= 9)
        )
        if is_heading:
            blocks.append(Block("heading", chunk, 2, page_number))
        elif re.match(r"^([-•●◦▪]|\d+[.)])\s+", chunk):
            blocks.append(Block("bullet", re.sub(r"^([-•●◦▪]|\d+[.)])\s+", "", chunk), 1, page_number))
        else:
            blocks.append(Block("paragraph", chunk, 1, page_number))
    return blocks


def _extract_pdf_pages(path: Path) -> tuple[list[str], list[str]]:
    notes: list[str] = []
    pages: list[str] = []
    try:
        import fitz  # PyMuPDF

        with fitz.open(str(path)) as pdf:
            for page in pdf:
                text = page.get_text("text") or ""
                if len(text.strip()) < 30:
                    ocr_text = _ocr_pdf_page(page)
                    if ocr_text:
                        text = ocr_text
                        notes.append("OCR was used on at least one scanned page.")
                pages.append(text)
        return pages, notes
    except ImportError:
        pass
    except Exception as exc:  # noqa: BLE001
        notes.append(f"PyMuPDF could not read the PDF ({exc}); used basic extraction.")

    try:
        from pypdf import PdfReader

        reader = PdfReader(str(path))
        for page in reader.pages:
            pages.append(page.extract_text() or "")
    except Exception as exc:  # noqa: BLE001
        raise ExtractionError(f"Could not read the PDF: {exc}") from exc
    return pages, notes


def _ocr_pdf_page(page) -> str:
    try:
        import pytesseract
        from PIL import Image

        if settings.tesseract_cmd:
            pytesseract.pytesseract.tesseract_cmd = settings.tesseract_cmd
        pytesseract.get_tesseract_version()
        pix = page.get_pixmap(dpi=180)
        image = Image.open(io.BytesIO(pix.tobytes("png")))
        return pytesseract.image_to_string(image)
    except Exception:  # noqa: BLE001
        return ""


def extract_pdf(path: Path) -> ExtractionResult:
    raw_pages, notes = _extract_pdf_pages(path)
    blocks: list[Block] = []
    pages: list[str] = []
    for index, raw in enumerate(raw_pages, start=1):
        text = _normalise_pdf_text(raw)
        pages.append(text)
        blocks.extend(_pdf_blocks_from_page(raw, index))
    text = "\n\n".join(page for page in pages if page).strip()
    if not text:
        raise ExtractionError(
            "No selectable text was found in this PDF. It may be a scanned image. "
            "Install Tesseract OCR to process scanned PDFs."
        )
    word_count = count_words(text)
    return ExtractionResult(
        text=text,
        blocks=blocks or [Block("paragraph", text, 1, 1)],
        pages=pages or [text],
        page_count=max(len(pages), 1),
        word_count=word_count,
        notes=notes,
    )


# --------------------------------------------------------------- text/md
def extract_text_file(path: Path, ext: str) -> ExtractionResult:
    try:
        raw = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        raw = path.read_text(encoding="cp1252", errors="replace")
    raw = raw.replace("\r\n", "\n").replace("\r", "\n")
    blocks: list[Block] = []
    page = 1
    words_on_page = 0
    for block_raw in re.split(r"\n\s*\n", raw):
        block_raw = block_raw.strip()
        if not block_raw:
            continue
        heading = re.match(r"^(#{1,6})\s+(.*)$", block_raw) if ext == ".md" else None
        if heading:
            level = len(heading.group(1))
            new_block = Block("heading", heading.group(2).strip(), min(level, 3), page)
        elif ext == ".md" and re.match(r"^[-*+]\s+", block_raw):
            new_block = Block("bullet", re.sub(r"^[-*+]\s+", "", block_raw), 1, page)
        else:
            new_block = Block("paragraph", block_raw, 1, page)
        blocks.append(new_block)
        words_on_page += count_words(block_raw)
        if words_on_page > 480:
            page += 1
            words_on_page = 0
    text = raw.strip()
    if not text:
        raise ExtractionError("The file is empty.")
    word_count = count_words(text)
    page_count = max(page, (word_count + 499) // 500, 1)
    pages = [""] * page_count
    for block in blocks:
        idx = min(block.page - 1, page_count - 1)
        pages[idx] = (pages[idx] + "\n\n" + block.text).strip()
    return ExtractionResult(
        text=text,
        blocks=blocks or [Block("paragraph", text, 1, 1)],
        pages=[p or text for p in pages] or [text],
        page_count=page_count,
        word_count=word_count,
    )


# ------------------------------------------------------------------ entry
def extract_file(path: Path) -> ExtractionResult:
    ext = path.suffix.lower()
    if ext == ".docx":
        return extract_docx(path)
    if ext == ".pdf":
        return extract_pdf(path)
    if ext in {".txt", ".md"}:
        return extract_text_file(path, ext)
    if ext == ".doc":
        with tempfile.TemporaryDirectory(prefix="docmind-doc-") as tmp:
            converted = convert_with_libreoffice(path, "docx", Path(tmp))
            result = extract_docx(converted)
            result.notes.append("Legacy .doc was converted with LibreOffice before reading.")
            return result
    raise ExtractionError(f"Unsupported file type: {ext or 'unknown'}")


def extract_bytes(filename: str, content: bytes) -> ExtractionResult:
    ext, _mime = validate_upload(filename, content)
    suffix = ext
    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as handle:
        handle.write(content)
        temp_path = Path(handle.name)
    try:
        return extract_file(temp_path)
    finally:
        temp_path.unlink(missing_ok=True)
