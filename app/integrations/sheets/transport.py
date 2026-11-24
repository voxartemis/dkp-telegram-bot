"""Small Google Sheets REST client. Blocking I/O stays outside the bot loop."""

import asyncio
import random
from pathlib import Path
from typing import Any, Protocol

from .models import SheetsConfigurationError, SheetsUnavailable


class SheetsTransport(Protocol):
    async def request(
        self, method: str, path: str, *, params: dict | None = None,
        json: dict | None = None,
    ) -> dict[str, Any]: ...

    async def close(self) -> None: ...


class GoogleSheetsTransport:
    """One non-thread-safe AuthorizedSession, protected by an async lock.

    Reads retry transient errors. Writes deliberately do not retry here: the
    service re-reads the ledger before a fixed-range retry. Raw request bodies,
    credentials, tokens and response bodies are never included in exceptions.
    """

    def __init__(self, spreadsheet_id: str, credentials_file: str | Path):
        from google.auth.transport.requests import AuthorizedSession
        from google.oauth2.service_account import Credentials

        try:
            credentials = Credentials.from_service_account_file(
                str(credentials_file),
                scopes=["https://www.googleapis.com/auth/spreadsheets"],
            )
        except (OSError, ValueError) as exc:
            raise SheetsConfigurationError(
                "Не удалось прочитать service account credentials."
            ) from exc
        self._session = AuthorizedSession(credentials)
        self._base = f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}"
        self._lock = asyncio.Lock()

    async def request(self, method, path, *, params=None, json=None):
        import requests
        from google.auth.exceptions import GoogleAuthError

        attempts = 4 if method == "GET" else 1
        async with self._lock:
            for attempt in range(attempts):
                try:
                    response = await asyncio.to_thread(
                        self._session.request, method, self._base + path,
                        params=params, json=json, timeout=(10, 40),
                    )
                except requests.RequestException:
                    if attempt == attempts - 1:
                        raise SheetsUnavailable("Google Sheets: сетевая ошибка.") from None
                except GoogleAuthError:
                    raise SheetsConfigurationError(
                        "Google Sheets: ошибка авторизации service account. Проверьте credentials и доступ."
                    ) from None
                else:
                    if response.status_code < 400:
                        try:
                            return response.json()
                        except ValueError:
                            raise SheetsUnavailable("Google Sheets: некорректный ответ.") from None
                    if response.status_code not in {429, 500, 502, 503, 504}:
                        raise SheetsConfigurationError(
                            f"Google Sheets HTTP {response.status_code}: проверьте доступ, ID и формат таблицы."
                        )
                    if attempt == attempts - 1:
                        raise SheetsUnavailable(f"Google Sheets HTTP {response.status_code}.")
                await asyncio.sleep(min(2 ** attempt + random.random(), 8))
        raise SheetsUnavailable("Google Sheets: запрос не завершён.")

    async def close(self):
        await asyncio.to_thread(self._session.close)
