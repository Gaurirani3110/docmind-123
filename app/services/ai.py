"""Thin client for any OpenAI-compatible chat/embeddings API.

The API key only ever lives on the server. When it is missing we raise
AIUnavailable so routes can return an explicit setup message instead of
pretending to be an AI.
"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from typing import Any

from ..config import settings


class AIUnavailable(Exception):
    """The AI provider is not configured."""


class AIError(Exception):
    """The provider returned an error or an unusable response."""


def _endpoint(path: str) -> str:
    base = settings.ai_base_url.rstrip("/")
    return f"{base}/{path.lstrip('/')}"


def _request(path: str, payload: dict[str, Any]) -> dict[str, Any]:
    if not settings.ai_configured:
        raise AIUnavailable(
            "AI is not configured. Add AI_API_KEY to backend/.env and restart the server."
        )
    data = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        _endpoint(path),
        data=data,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {settings.ai_api_key}",
            "User-Agent": "DocMind/1.0",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=settings.ai_timeout_seconds) as response:
            body = response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            parsed = json.loads(exc.read().decode("utf-8"))
            detail = (
                parsed.get("error", {}).get("message")
                if isinstance(parsed.get("error"), dict)
                else str(parsed.get("error") or parsed)[:500]
            )
        except Exception:  # noqa: BLE001
            detail = exc.reason if isinstance(exc.reason, str) else ""
        raise AIError(
            f"AI provider returned HTTP {exc.code}."
            + (f" {detail}" if detail else "")
        ) from exc
    except urllib.error.URLError as exc:
        raise AIError(
            "Could not reach the AI provider. Check AI_BASE_URL and your network connection."
        ) from exc
    except TimeoutError as exc:
        raise AIError("The AI provider timed out. Please try again.") from exc
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError as exc:
        raise AIError("The AI provider returned an invalid response.") from exc
    if not isinstance(parsed, dict):
        raise AIError("The AI provider returned an invalid response.")
    return parsed


def chat(
    messages: list[dict[str, str]],
    *,
    temperature: float = 0.25,
    max_tokens: int = 1800,
    json_mode: bool = False,
) -> str:
    payload: dict[str, Any] = {
        "model": settings.ai_model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    if json_mode:
        payload["response_format"] = {"type": "json_object"}
    parsed = _request("chat/completions", payload)
    try:
        content = parsed["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise AIError("The AI provider returned an empty answer.") from exc
    if isinstance(content, list):
        content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
    if not isinstance(content, str) or not content.strip():
        raise AIError("The AI provider returned an empty answer.")
    return content.strip()


def _extract_json(text: str) -> Any:
    text = text.strip()
    fenced = re.search(r"```(?:json)?\s*(.*?)```", text, re.DOTALL | re.IGNORECASE)
    if fenced:
        text = fenced.group(1).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    start = min(
        (idx for idx in (text.find("{"), text.find("[")) if idx != -1),
        default=-1,
    )
    if start != -1:
        for end in range(len(text), start, -1):
            candidate = text[start:end]
            try:
                return json.loads(candidate)
            except json.JSONDecodeError:
                continue
    raise AIError("The AI response was not valid JSON. Please try again.")


def chat_json(
    messages: list[dict[str, str]],
    *,
    temperature: float = 0.2,
    max_tokens: int = 2600,
) -> Any:
    text = chat(messages, temperature=temperature, max_tokens=max_tokens, json_mode=True)
    return _extract_json(text)


def embed(texts: list[str]) -> list[list[float]]:
    if not texts:
        return []
    if not settings.ai_configured or not settings.enable_embeddings:
        raise AIUnavailable("Embeddings are not configured.")
    vectors: list[list[float]] = []
    for start in range(0, len(texts), 48):
        batch = texts[start : start + 48]
        parsed = _request(
            "embeddings",
            {"model": settings.ai_embedding_model, "input": batch},
        )
        try:
            data = sorted(parsed["data"], key=lambda item: item.get("index", 0))
            vectors.extend([item["embedding"] for item in data])
        except (KeyError, TypeError) as exc:
            raise AIError("The AI provider returned invalid embeddings.") from exc
    return vectors


def is_configured() -> bool:
    return settings.ai_configured
