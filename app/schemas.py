"""Pydantic schemas shared by the routers."""
from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator


# ---------------------------------------------------------------- auth
class RegisterIn(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)


class LoginIn(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=128)


class PasswordChangeIn(BaseModel):
    current_password: str = Field(min_length=1)
    new_password: str = Field(min_length=8, max_length=128)


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    email: str
    settings: dict = Field(default_factory=dict)
    created_at: datetime


class TokenOut(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_at: datetime
    user: UserOut


# ------------------------------------------------------------ documents
class DocumentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    title: str
    original_filename: str
    mime: str
    ext: str
    size_bytes: int
    page_count: int
    word_count: int
    status: str
    category: str
    tags: list[str] = Field(default_factory=list)
    error: str | None = None
    created_at: datetime
    updated_at: datetime


class DocumentDetail(DocumentOut):
    text: str = ""
    text_preview: str = ""
    chunk_count: int = 0


class DocumentUpdateIn(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=255)
    category: str | None = Field(default=None, max_length=80)
    tags: list[str] | None = None

    @field_validator("tags")
    @classmethod
    def _clean_tags(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return value
        cleaned: list[str] = []
        for tag in value:
            tag = tag.strip()[:40]
            if tag and tag.lower() not in {t.lower() for t in cleaned}:
                cleaned.append(tag)
        return cleaned[:12]


# -------------------------------------------------------------- chat
class ConversationIn(BaseModel):
    title: str | None = Field(default=None, max_length=255)
    document_ids: list[str] = Field(min_length=1, max_length=10)


class ConversationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    title: str
    document_ids: list[str]
    created_at: datetime
    updated_at: datetime
    message_count: int = 0
    preview: str = ""
    documents: list[dict] = Field(default_factory=list)


class MessageOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    role: str
    content: str
    sources: list[dict] = Field(default_factory=list)
    created_at: datetime


class ChatIn(BaseModel):
    content: str = Field(min_length=1, max_length=8000)


class ChatReply(BaseModel):
    message: MessageOut
    sources: list[dict] = Field(default_factory=list)


# ---------------------------------------------------------- smartpage
SmartMode = Literal["summary", "complete", "report"]


class SmartPageOptions(BaseModel):
    mode: SmartMode = "summary"
    font_family: str = Field(default="Calibri", max_length=80)
    font_size: float = Field(default=10.5, ge=7, le=14)
    margin_mm: float = Field(default=16, ge=10, le=30)
    accent: str = Field(default="#4f46e5", pattern=r"^#[0-9a-fA-F]{6}$")
    include_source: bool = True
    include_title: bool = True
    allow_two_pages: bool = False
    language: Literal["en", "hi"] = "en"
    title_override: str | None = Field(default=None, max_length=200)


class SmartPageGenerateIn(BaseModel):
    document_id: str
    options: SmartPageOptions = Field(default_factory=SmartPageOptions)


class SmartBlock(BaseModel):
    type: Literal[
        "title", "subtitle", "meta", "heading", "subheading", "paragraph", "bullet",
        "key", "quote", "divider", "spacer"
    ] = "paragraph"
    text: str = Field(default="", max_length=6000)
    level: int = Field(default=1, ge=1, le=3)


class SmartPageRenderIn(BaseModel):
    document_id: str
    blocks: list[SmartBlock] = Field(min_length=1, max_length=250)
    options: SmartPageOptions = Field(default_factory=SmartPageOptions)
    original_output_id: str | None = None


# -------------------------------------------------------------- study
StudyTool = Literal[
    "notes", "mcq", "short_questions", "long_questions", "flashcards",
    "mindmap", "explanation"
]


class StudyGenerateIn(BaseModel):
    document_ids: list[str] = Field(min_length=1, max_length=6)
    tool: StudyTool
    language: Literal["en", "hi"] = "en"
    count: int = Field(default=8, ge=3, le=20)
    difficulty: Literal["easy", "medium", "hard"] = "medium"
    focus: str = Field(default="", max_length=300)


# ------------------------------------------------------------ compare
class CompareIn(BaseModel):
    document_a_id: str
    document_b_id: str
    include_ai: bool = True


# ----------------------------------------------------------- settings
class NotificationPrefs(BaseModel):
    product: bool = True
    weekly: bool = False
    security: bool = True


class SettingsUpdateIn(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=120)
    theme: Literal["light", "dark", "system"] | None = None
    language: Literal["en", "hi"] | None = None
    notifications: NotificationPrefs | None = None


class OutputOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    document_id: str | None
    kind: str
    format: str
    filename: str
    meta: dict = Field(default_factory=dict)
    created_at: datetime


class ApiMessage(BaseModel):
    message: str
    detail: Any | None = None
