"""Провайдер-агностичный слой LLM.

Зачем абстракция: у извлечения из бланка и у диалога разная цена ошибки,
поэтому под них осознанно разные модели.

    Извлечение — ошибка асимметрична и молчалива. Неверное число не выдаёт
    себя ничем, ложится в архив и годами портит тренды и вердикты RCV.
    Модель сюда выбирается замером на реальных бланках, а не предпочтением.

    Диалог — все числа посчитаны детерминированным кодом, модель только
    формулирует словами. Ошибиться в арифметике не может, потому что не
    считает её. Здесь берём то, что дешевле.

Поддерживаются два протокола: Anthropic и OpenAI-совместимый (z.ai/GLM,
локальные раздачи и почти всё остальное).
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import httpx

# Форматы, которые модели принимают как изображение.
IMAGE_MIME = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
}


@dataclass(frozen=True)
class LLMConfig:
    provider: str          # "anthropic" | "openai_compat"
    model: str
    api_key: str
    base_url: str | None = None
    max_tokens: int = 8192
    temperature: float = 0.0   # извлечение должно быть воспроизводимым


class LLMError(RuntimeError):
    pass


def encode_image(path: Path) -> tuple[str, str]:
    """Файл → (mime, base64). Общий формат для обоих протоколов."""
    suffix = path.suffix.lower()
    mime = IMAGE_MIME.get(suffix)
    if mime is None:
        raise LLMError(f"Неподдерживаемый формат изображения: {suffix}")
    return mime, base64.b64encode(path.read_bytes()).decode("ascii")


class VisionExtractor(Protocol):
    """Что должен уметь провайдер для разбора бланка."""

    async def extract(
        self, images: list[Path], prompt: str, json_schema: dict[str, Any]
    ) -> dict[str, Any]: ...


# --------------------------------------------------------------------------


class AnthropicClient:
    """Протокол Anthropic Messages API."""

    def __init__(self, config: LLMConfig) -> None:
        self.config = config
        self.base_url = config.base_url or "https://api.anthropic.com"

    async def extract(
        self, images: list[Path], prompt: str, json_schema: dict[str, Any]
    ) -> dict[str, Any]:
        content: list[dict[str, Any]] = []
        for path in images:
            mime, data = encode_image(path)
            content.append(
                {
                    "type": "image",
                    "source": {"type": "base64", "media_type": mime, "data": data},
                }
            )
        content.append({"type": "text", "text": prompt})

        # Принудительный вызов инструмента — надёжнее, чем просить JSON текстом.
        tool = {
            "name": "record_lab_report",
            "description": "Записать извлечённые из бланка результаты",
            "input_schema": json_schema,
        }

        payload = {
            "model": self.config.model,
            "max_tokens": self.config.max_tokens,
            "temperature": self.config.temperature,
            "tools": [tool],
            "tool_choice": {"type": "tool", "name": "record_lab_report"},
            "messages": [{"role": "user", "content": content}],
        }

        async with httpx.AsyncClient(timeout=180) as client:
            resp = await client.post(
                f"{self.base_url}/v1/messages",
                json=payload,
                headers={
                    "x-api-key": self.config.api_key,
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json",
                },
            )
        if resp.status_code >= 400:
            raise LLMError(f"Anthropic {resp.status_code}: {resp.text[:400]}")

        for block in resp.json().get("content", []):
            if block.get("type") == "tool_use":
                return block["input"]
        raise LLMError("Модель не вызвала инструмент — ответ без структуры")


class OpenAICompatClient:
    """OpenAI-совместимый протокол: z.ai (GLM), локальные раздачи и прочие.

    Для z.ai base_url обычно https://api.z.ai/api/paas/v4
    Модели с поддержкой изображений: glm-4.5v и новее.
    """

    def __init__(self, config: LLMConfig) -> None:
        if not config.base_url:
            raise LLMError("Для openai_compat обязателен base_url")
        self.config = config
        self.base_url = config.base_url.rstrip("/")

    async def extract(
        self, images: list[Path], prompt: str, json_schema: dict[str, Any]
    ) -> dict[str, Any]:
        content: list[dict[str, Any]] = []
        for path in images:
            mime, data = encode_image(path)
            content.append(
                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{data}"}}
            )
        content.append({"type": "text", "text": prompt})

        payload = {
            "model": self.config.model,
            "max_tokens": self.config.max_tokens,
            "temperature": self.config.temperature,
            "messages": [{"role": "user", "content": content}],
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": "record_lab_report",
                        "description": "Записать извлечённые из бланка результаты",
                        "parameters": json_schema,
                    },
                }
            ],
            "tool_choice": {
                "type": "function",
                "function": {"name": "record_lab_report"},
            },
        }

        async with httpx.AsyncClient(timeout=180) as client:
            resp = await client.post(
                f"{self.base_url}/chat/completions",
                json=payload,
                headers={
                    "Authorization": f"Bearer {self.config.api_key}",
                    "Content-Type": "application/json",
                },
            )
        if resp.status_code >= 400:
            raise LLMError(f"{self.base_url} {resp.status_code}: {resp.text[:400]}")

        message = resp.json()["choices"][0]["message"]
        calls = message.get("tool_calls") or []
        if calls:
            return json.loads(calls[0]["function"]["arguments"])

        # Не все совместимые реализации честно поддерживают tool_choice —
        # пробуем вытащить JSON из обычного ответа.
        text = (message.get("content") or "").strip()
        if text.startswith("```"):
            text = text.split("```")[1].removeprefix("json").strip()
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise LLMError(f"Ответ не разобран как JSON: {text[:300]}") from exc


def build_client(config: LLMConfig) -> VisionExtractor:
    if config.provider == "anthropic":
        return AnthropicClient(config)
    if config.provider == "openai_compat":
        return OpenAICompatClient(config)
    raise LLMError(f"Неизвестный провайдер: {config.provider}")
