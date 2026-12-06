"""Application configuration.

Values can be provided through environment variables or a .env file next to
the backend package. Nothing in this module is ever exposed to the browser.
"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parents[1]


class Settings(BaseSettings):
    app_name: str = "DocMind"
    environment: str = "development"
    api_prefix: str = "/api"

    # Security -------------------------------------------------------------
    secret_key: str = "docmind-development-secret-change-me"
    access_token_days: int = 7
    cors_origins: str = "http://localhost:5173,http://127.0.0.1:5173,http://localhost:4173"

    # Storage --------------------------------------------------------------
    data_dir: Path = BACKEND_DIR / "data"
    database_url: str = ""  # falls back to SQLite inside data/
    max_upload_mb: int = 25
    max_text_chars: int = 800_000

    # Demo account ---------------------------------------------------------
    seed_demo: bool = True
    demo_email: str = "demo@docmind.app"
    demo_password: str = "demo1234"

    # AI (any OpenAI-compatible endpoint: OpenAI, Groq, OpenRouter, Gemini)
    ai_api_key: str = ""
    ai_base_url: str = "https://api.openai.com/v1"
    ai_model: str = "gpt-4o-mini"
    ai_embedding_model: str = "text-embedding-3-small"
    ai_provider_label: str = "OpenAI-compatible"
    ai_timeout_seconds: int = 90
    enable_embeddings: bool = True

    # Optional converters --------------------------------------------------
    libreoffice_path: str = ""
    tesseract_cmd: str = ""

    model_config = SettingsConfigDict(
        env_file=(str(BACKEND_DIR / ".env"), ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    @property
    def resolved_database_url(self) -> str:
        if self.database_url:
            # Make sure SQLite paths live inside the backend folder when relative.
            if self.database_url.startswith("sqlite") and ":memory:" not in self.database_url:
                return self.database_url
            return self.database_url
        return f"sqlite:///{(self.data_dir / 'docmind.db').as_posix()}"

    @property
    def uploads_dir(self) -> Path:
        return self.data_dir / "uploads"

    @property
    def outputs_dir(self) -> Path:
        return self.data_dir / "outputs"

    @property
    def origins(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

    @property
    def ai_configured(self) -> bool:
        return bool(self.ai_api_key.strip() and self.ai_model.strip())

    @property
    def ai_public_status(self) -> dict:
        return {
            "configured": self.ai_configured,
            "model": self.ai_model if self.ai_configured else None,
            "provider": self.ai_provider_label if self.ai_configured else None,
            "embeddings": bool(self.ai_configured and self.enable_embeddings),
            "setup_hint": (
                "Set AI_API_KEY (and optionally AI_BASE_URL / AI_MODEL) in "
                "backend/.env, then restart the server."
            ),
        }


@lru_cache
def get_settings() -> Settings:
    settings = Settings()
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    settings.uploads_dir.mkdir(parents=True, exist_ok=True)
    settings.outputs_dir.mkdir(parents=True, exist_ok=True)
    return settings


settings = get_settings()
