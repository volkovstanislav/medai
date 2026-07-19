"""Конфигурация из переменных окружения."""

from __future__ import annotations

from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    database_url: str = "sqlite+aiosqlite:///./data/medai.db"

    bot_token: str = ""
    # Хранится строкой: pydantic-settings пытается разобрать список как JSON
    # прямо из .env и падает на пустом значении. Разбираем сами ниже.
    allowed_user_ids_raw: str = Field(default="", alias="ALLOWED_USER_IDS")

    # --- LLM: разные модели под разные задачи ---
    # Извлечение из бланка: цена ошибки высокая, выбирается замером.
    parser_provider: str = "anthropic"          # anthropic | openai_compat
    parser_model: str = "claude-opus-4-8"
    parser_api_key: str = ""
    parser_base_url: str = ""

    # Диалог: все числа считает Python, модель только формулирует.
    chat_provider: str = "anthropic"
    chat_model: str = "claude-opus-4-8"
    chat_api_key: str = ""
    chat_base_url: str = ""

    # Общий ключ Anthropic — используется, если специфичный не задан.
    anthropic_api_key: str = ""

    def llm_config(self, task: str) -> "LLMConfig":
        """Собрать конфиг LLM под задачу: 'parser' или 'chat'."""
        from medai.llm.base import LLMConfig

        provider = getattr(self, f"{task}_provider")
        key = getattr(self, f"{task}_api_key") or (
            self.anthropic_api_key if provider == "anthropic" else ""
        )
        base = getattr(self, f"{task}_base_url") or None
        return LLMConfig(
            provider=provider,
            model=getattr(self, f"{task}_model"),
            api_key=key,
            base_url=base,
        )

    storage_dir: Path = PROJECT_ROOT / "storage"

    whoop_client_id: str = ""
    whoop_client_secret: str = ""
    whoop_redirect_uri: str = ""

    hae_ingest_token: str = ""

    @property
    def allowed_user_ids(self) -> list[int]:
        """Список id из строки вида "123,456"."""
        return [
            int(part)
            for part in self.allowed_user_ids_raw.replace(" ", "").split(",")
            if part.isdigit()
        ]

    @property
    def is_sqlite(self) -> bool:
        return self.database_url.startswith("sqlite")


settings = Settings()
