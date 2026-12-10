# DKP Telegram Bot

**Telegram submissions, screenshot evidence, assisted review and a Google Sheets ledger — one complete workflow.**

[Русский](README.ru.md) · [See the examples](docs/examples/README.md) · [Operations guide (RU)](docs/operations.ru.md)

Built by [Artem / voxartemis](https://github.com/voxartemis) for the BlackWood gaming clan. This is an independently developed project and a portfolio case for custom Telegram workflow automation.

Members submit evidence in chat. An external agent reviews it. Application rules validate the agent's response. An administrator makes the final decision in Google Sheets, and members can check their balance in Telegram.

**The service this demonstrates:** a Telegram bot that collects structured requests and attachments, routes them for review, and keeps an existing spreadsheet as the team's working record.

## The problem and the working solution

DKP is a points system used by a gaming community to account for participation and contributions. Here, members submit recruited players and screenshots as evidence. The workflow needs to connect each submission to the right member and month, check eligibility and duplicates, and keep the final decision with the clan administrator.

| Operational need | Implemented in this project |
| --- | --- |
| Know who is submitting | Telegram account binding to a main character, approved by an administrator |
| Collect complete evidence | Guided submission of names and screenshots, with persistent drafts |
| Review screenshot-based claims | External agent interface, structured results and application-level validation |
| Keep control over awards | New ledger rows remain `На проверке` (pending review); approval is manual |
| Avoid a second source of balances | Google Sheets is the authoritative ledger; the bot reads its values |
| Recover from interrupted processing | Stored jobs, checkpoints, write deduplication and notification queues |

This repository documents the implementation. It does not claim measured time savings, customer revenue or a paid client engagement.

## What it looks like

The current bot interface is **Russian**; English documentation does not imply an English bot UI. The examples below use **synthetic identities and data**, rendered by the actual application code. They are not screenshots of a live customer conversation.

### 1. Registration and member menu

An administrator receives a registration card and chooses `Подтвердить` / `Отклонить` (approve / reject). Once bound, a member sees:

```text
Мой DKP
Внести учеников | Мои окна
Правила DKP | Как получить DKP
```

These open the member's balance, recruit submission, alternate characters and reference information. Binding a Telegram account does not automatically grant eligibility for every accounting period.

### 2. A submission with three different outcomes

The member enters names and uploads screenshot evidence. Repeated names are normalized: `Orion, ORION, Lyra, Vega` becomes `Orion, Lyra, Vega`.

In the demonstration, the external agent's observations are supplied as fixtures. The application's validator and report formatter produce:

```text
CRP-DEMO-001 — DemoMain
Период: Декабрь 2026
Подано учеников: 3
PASS: 1  REVIEW: 1  FAIL: 1
Потенциальное DKP: 10
```

| Recruit | Evidence in the fixture | Validated recommendation |
| --- | --- | --- |
| Orion | Clan membership confirmed; contribution 10,000 | Pass |
| Lyra | Contribution cannot be read reliably | Manual review |
| Vega | Contribution 9,000, below the required 10,000 | Fail, even though the supplied agent response said pass |

**A pass is a recommendation, not an award.** The report states that the submission awaits manual review. The agent cannot approve points in the ledger.

### 3. Manual decision → updated balance

The administrator reviews the evidence and changes the status in Google Sheets. Sheet formulas determine the balance; the bot displays it.

| Demo balance | Before manual approval | After manual approval |
| --- | ---: | ---: |
| Recruit points | 0 | 10 |
| Total | 300 | 310 |

These are two synthetic Sheet-value fixtures illustrating the display before and after a decision. The demo does not connect to Sheets or modify a real balance.

**[Read the complete walkthrough and actual message output →](docs/examples/README.md)**

## What makes the workflow dependable

- **Explicit authority:** Google Sheets owns balances. SQLite stores identities, drafts, submissions, jobs and processing state.
- **Checks after AI:** typed responses and deterministic rules check submission identity, evidence references, roster eligibility, duplicates and contribution thresholds. This validates the response against known context; it does not prove that the agent read an image correctly.
- **Human approval:** the agent writes pending-review results. Final confirmation or rejection belongs to the administrator.
- **Period boundaries:** a submission belongs to its submission month, even when review happens later. Eligibility is checked against the relevant roster.
- **Recovery:** persistent drafts, job checkpoints and deduplicated ledger writes support retries. Ambiguous Telegram delivery can still result in a repeated notification; this is not an exactly-once messaging guarantee.
- **Member self-service:** participants can view their balance and manage alternate characters without a separate web panel.

## Architecture

```mermaid
flowchart TD
    member["Member in Telegram"] --> bot["Bot: registration and submissions"]
    bot --> state["SQLite: drafts, evidence and jobs"]
    state --> agent["External screenshot-review agent"]
    agent --> checks["Schema and business-rule validation"]
    checks --> pending["Google Sheets: pending review"]
    pending --> admin["Administrator reviews evidence"]
    admin --> ledger["Google Sheets: confirmed ledger"]
    ledger --> bot
```

**Stack:** Python 3.12+, aiogram 3, SQLAlchemy 2, SQLite in WAL mode, Alembic, Pydantic, Google Sheets API, Docker Compose. Dependencies are locked with `uv`.

Screenshot interpretation is performed by an **external agent**. The documented workflow uses a separately operated Codex agent through prepare/apply/report commands. File and HTTP adapters are also provided. The repository does not bundle a vision model or an automatically configured model subscription. Scheduling, agent access and any provider costs must be configured separately.

## Commission a similar workflow

**I build Telegram bots for requests, evidence collection and approval workflows connected to Google Sheets.** This case provides a concrete foundation for that service.

A first project can cover one agreed workflow:

- Define participants, request fields, attachments, statuses and acceptance criteria.
- Implement the bot and connect the agreed spreadsheet structure.
- Add validation, administrator review, status messages and recovery paths.
- Deploy to the client's infrastructure and hand over source code, configuration instructions and an operator walkthrough.

AI-assisted attachment review is an optional extension, scoped around the actual documents and examples. A suitable starting point is one form, one review path and one destination table. Price and delivery time depend on those boundaries and available access; hosting and external APIs are agreed separately.

Examples of adaptations to discuss include field reports with photos, community contribution tracking and internal requests requiring approval. These are potential adaptations, **not additional delivered client cases**. CRM integrations, payments, multilingual interfaces and multi-tenant operation require separate implementation.

**To discuss a project:** use the channel where you received this portfolio and send a sample request, who approves it, and the spreadsheet or system that should receive the result. Author: [Artem / voxartemis](https://github.com/voxartemis).

## Run the examples locally

Requires Python 3.12+ and `uv`. Run from the repository root:

```bash
uv sync --frozen
uv run python scripts/demo_case.py
uv run pytest -q
uv run ruff check app tests scripts/demo_case.py
```

The demonstration uses real formatters and validation with synthetic inputs. It needs no bot token, Google credentials, database or live model. It does not send Telegram messages. The committed output is in [`docs/examples/demo-output.txt`](docs/examples/demo-output.txt).

The test suite includes Telegram handler, registration, persistence, Sheets, agent protocol, verification, notification and end-to-end scenarios. Integration boundaries are mocked in tests; passing them is not a live-service health check.

## Run your own deployment

Read the [operations guide](docs/operations.ru.md) before starting a live bot. You need your own Telegram token, administrator IDs, Google service account, a spreadsheet matching the documented schema, persistent storage and a separately configured agent if you want screenshot review.

**Set your own `GOOGLE_SPREADSHEET_ID`.** Existing configuration and operational documentation contain references to the original deployment; do not treat them as shared demo resources. Keep `.env`, credentials and runtime data out of Git. Deployment-specific network settings must be reviewed for your host.

## Documentation

| Document | Purpose |
| --- | --- |
| [Examples — English](docs/examples/README.md) / [Русский](docs/examples/README.ru.md) | Reproducible scenarios and message output |
| [Operations guide (RU)](docs/operations.ru.md) | Installation, configuration, commands and recovery |
| [Google Sheets schema](docs/sheets.md) | Ledger structure and status rules |
| [Agent protocol](docs/agent-protocol.md) | External review contract |
| [Agent operations](docs/daily-agent.md) | Scheduled processing and manual decisions |
| [Project boundaries](docs/project-boundaries.md) | Repository and deployment dependencies |
| [End-to-end tests](tests/test_end_to_end.py) | Executable workflow coverage |

The implemented product is the DKP workflow. The `events` and `bosses` packages are placeholders, not delivered features. No open-source license is currently included; public visibility alone does not grant a reuse license.
