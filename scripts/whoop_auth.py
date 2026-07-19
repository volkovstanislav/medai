"""Разовая авторизация в Whoop.

Поднимает временный локальный сервер на порту 8000, открывает браузер,
ловит редирект с кодом, обменивает его на токены и кладёт их в базу.

Запуск:
    python scripts/whoop_auth.py

Дальше токены обновляются сами по refresh token — повторять не нужно.
"""

from __future__ import annotations

import asyncio
import sys
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from medai.config import settings  # noqa: E402
from medai.db import init_db, session_scope  # noqa: E402
from medai.whoop import oauth  # noqa: E402

PORT = 8000

PAGE = """<!doctype html><meta charset="utf-8">
<style>body{{font-family:system-ui;padding:3rem;color:#111}}</style>
<h2>{title}</h2><p>{text}</p>"""

_result: dict[str, str] = {}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        query = parse_qs(urlparse(self.path).query)

        if "code" in query:
            _result["code"] = query["code"][0]
            _result["state"] = (query.get("state") or [""])[0]
            body = PAGE.format(
                title="Готово ✅",
                text="Авторизация прошла. Можно закрыть вкладку и вернуться в терминал.",
            )
        else:
            error = (query.get("error") or ["неизвестная ошибка"])[0]
            _result["error"] = error
            body = PAGE.format(title="Не получилось ❌", text=error)

        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(body.encode("utf-8"))

    def log_message(self, *args: object) -> None:
        """Молчим: обычный лог HTTP-сервера тут только мешает."""


async def main() -> None:
    if not settings.whoop_client_id or not settings.whoop_client_secret:
        raise SystemExit("WHOOP_CLIENT_ID / WHOOP_CLIENT_SECRET не заданы в .env")

    await init_db()

    if len(sys.argv) > 1 and sys.argv[1].startswith("--scopes="):
        oauth.SCOPES = sys.argv[1].split("=", 1)[1].split(",")
        print(f"Диагностика, scopes: {' '.join(oauth.SCOPES)}")

    url, state = oauth.authorize_url()
    print("Открываю браузер для авторизации в Whoop…")
    print(f"Если не открылось — перейди сам:\n{url}\n")
    webbrowser.open(url)

    server = HTTPServer(("localhost", PORT), Handler)
    server.timeout = 300
    print(f"Жду редирект на http://localhost:{PORT}/whoop/callback …")
    while not _result:
        server.handle_request()
    server.server_close()

    if "error" in _result:
        raise SystemExit(f"Whoop вернул ошибку: {_result['error']}")

    if _result.get("state") != state:
        # Защита от подмены: пришёл ответ не на наш запрос.
        raise SystemExit("state не совпал — авторизация отклонена")

    print("Меняю код на токены…")
    payload = await oauth.exchange_code(_result["code"])

    async with session_scope() as session:
        token = await oauth.store(session, payload)
        has_refresh = bool(token.refresh_token)
        expires = token.expires_at

    print(f"Токен сохранён. Действует до {expires} UTC.")
    if has_refresh:
        print("Refresh token получен — повторная авторизация не понадобится.")
    else:
        print(
            "ВНИМАНИЕ: refresh token НЕ получен. Проверь, что в приложении\n"
            "на developer-dashboard.whoop.com включён scope 'offline',\n"
            "иначе через час синхронизация встанет."
        )
    print("\nТеперь можно синхронизировать: python scripts/whoop_sync.py")


if __name__ == "__main__":
    asyncio.run(main())
