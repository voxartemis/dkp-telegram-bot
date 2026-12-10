# BlackWood Bot

Корень проекта — каталог, содержащий этот файл, `pyproject.toml` и `docker-compose.yml`.
Все команды разработки выполняются из него. Родительский каталог L2Agent,
его `tools`, Node.js-пакеты и настройки не являются зависимостями бота.

- Установка окружения: `uv sync --frozen`. Проверки: `uv run pytest -q`, `uv run ruff check app tests`.
- Запуск и конфигурация: `docs/operations.ru.md`. Кейс: `README.md` / `README.ru.md`. Формат ledger: `docs/sheets.md`.
- Ежедневный агент: `docs/daily-agent.md`, протокол: `docs/agent-protocol.md`.
- Google Sheet — единственный ledger: https://docs.google.com/spreadsheets/d/1ELRs34Wbg09fvpuVK24WjPW5lEn1BSlx4O049XdYqhU/edit
- Не подтверждать DKP автоматически. AI записывает только «На проверке».
- Период заявки определяется датой подачи и календарным месяцем; смена месяца не переносит начисление.
- Ники сравниваются через Unicode NFKC + casefold, исходное написание сохраняется.
- `.env`, `secrets/`, `data/`, локальные Python/venv, архивы и резервные копии не публикуются в Git.
- Не выводить токены, ключи или содержимое credentials в сообщения и журналы.
- Production SQLite и изображения находятся на VPS внутри `/home/artin/blackwood-bot/data`.
  Не создавать локальную пустую базу вместо проверки production.
- При работе с VPS сохранять существующую сеть, VPN, RustDesk и reverse proxy.
  Настройки конкретного VPS описаны в `deploy/vps.compose.yml`.
