"""OAuth 2.0 для Whoop.

Эндпоинты и правила — из документации developer.whoop.com:

    авторизация: https://api.prod.whoop.com/oauth/oauth2/auth
    токен:       https://api.prod.whoop.com/oauth/oauth2/token

Ключевая деталь: refresh token выдаётся ТОЛЬКО если в запросе есть scope
`offline`. Без него токен протухнет через час и фоновая синхронизация
встанет, требуя ручной авторизации.
"""

from __future__ import annotations

import datetime as dt
import logging
import secrets
from urllib.parse import urlencode

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from medai.config import settings
from medai.models import OAuthToken, utcnow

log = logging.getLogger(__name__)

AUTH_URL = "https://api.prod.whoop.com/oauth/oauth2/auth"
TOKEN_URL = "https://api.prod.whoop.com/oauth/oauth2/token"
PROVIDER = "whoop"

SCOPES = [
    "read:recovery",
    "read:sleep",
    "read:workout",
    "read:cycles",
    "read:body_measurement",
    "offline",  # без него не будет refresh token
]


def authorize_url(state: str | None = None) -> tuple[str, str]:
    """Ссылка, которую надо открыть в браузере. Возвращает (url, state)."""
    state = state or secrets.token_urlsafe(16)
    params = {
        "client_id": settings.whoop_client_id,
        "redirect_uri": settings.whoop_redirect_uri,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "state": state,
    }
    return f"{AUTH_URL}?{urlencode(params)}", state


async def _post_token(data: dict[str, str]) -> dict:
    async with httpx.AsyncClient(timeout=60) as client:
        resp = await client.post(
            TOKEN_URL,
            data=data,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
    if resp.status_code >= 400:
        raise RuntimeError(f"Whoop OAuth {resp.status_code}: {resp.text[:300]}")
    return resp.json()


async def exchange_code(code: str) -> dict:
    """Код из редиректа → токены."""
    return await _post_token(
        {
            "grant_type": "authorization_code",
            "code": code,
            "client_id": settings.whoop_client_id,
            "client_secret": settings.whoop_client_secret,
            "redirect_uri": settings.whoop_redirect_uri,
        }
    )


async def refresh(refresh_token: str) -> dict:
    return await _post_token(
        {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": settings.whoop_client_id,
            "client_secret": settings.whoop_client_secret,
            "scope": "offline",
        }
    )


async def store(session: AsyncSession, payload: dict, user_id: int = 0) -> OAuthToken:
    """Сохранить или обновить токены."""
    token = await session.scalar(
        select(OAuthToken).where(
            OAuthToken.provider == PROVIDER, OAuthToken.user_id == user_id
        )
    )
    if token is None:
        token = OAuthToken(provider=PROVIDER, user_id=user_id, access_token="")
        session.add(token)

    token.access_token = payload["access_token"]
    # Whoop присылает новый refresh при обновлении; если не прислал — храним старый.
    token.refresh_token = payload.get("refresh_token") or token.refresh_token
    token.scope = payload.get("scope")
    if payload.get("expires_in"):
        token.expires_at = utcnow() + dt.timedelta(seconds=int(payload["expires_in"]))
    return token


async def valid_token(session: AsyncSession, user_id: int = 0) -> str | None:
    """Действующий access token, обновляя при необходимости."""
    token = await session.scalar(
        select(OAuthToken).where(
            OAuthToken.provider == PROVIDER, OAuthToken.user_id == user_id
        )
    )
    if token is None:
        return None

    if not token.is_expired:
        return token.access_token

    if not token.refresh_token:
        log.warning("Токен Whoop истёк, а refresh нет — нужна повторная авторизация")
        return None

    payload = await refresh(token.refresh_token)
    token = await store(session, payload, user_id)
    return token.access_token
