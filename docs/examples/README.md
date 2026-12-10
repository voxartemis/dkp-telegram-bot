# Workflow examples

[Portfolio and service](../../README.md) · [Русский](README.ru.md)

These examples use **synthetic data and real application functions**. They demonstrate message formatting and deterministic validation. They do not show a live Telegram session, run screenshot recognition, write to Google Sheets or award points. The existing bot UI is Russian; explanations here are in English.

## Registration

A member requests a binding to a main character. The administrator receives a registration card with two actions: approve or reject. The synthetic user ID below does not identify a real participant.

```text
Регистрация #42

Игрок: Demo Player
Username: не указан
Telegram ID: 100000001
Основа: DemoMain

Статус: Ждёт решения КЛ

Подтвердить | Отклонить
```

After approval, the member menu is:

```text
Мой DKP
Внести учеников | Мои окна
Правила DKP | Как получить DKP
```

The menu offers balance lookup, recruit submission, alternate-character management and reference information. Registration approval and eligibility in the monthly DKP roster are separate checks.

## Input normalization

The guided flow collects recruit names and screenshot evidence. Names are compared using Unicode NFKC and case folding; the original spelling is preserved for display. In this example `ORION` is a duplicate of `Orion`:

```text
Input: Orion, ORION, Lyra, Vega
Parsed: Orion, Lyra, Vega
```

The live submission flow requires at least two distinct images. This offline demo supplies image references only; it does not open or interpret images.

## Evidence review and validation

The fixture gives Orion a contribution of 10,000, leaves Lyra's contribution unreadable, and gives Vega 9,000. It deliberately labels Vega as a pass in the supplied agent response. Application rules override that recommendation because the required contribution is 10,000.

This produces the following actual report:

```text
CRP-DEMO-001 — DemoMain
Период: Декабрь 2026
Подано учеников: 3
PASS: 1  REVIEW: 1  FAIL: 1
Потенциальное DKP: 10

✅ Orion — BlackWood, за цикл 10 000, дублей нет
⚠️ Lyra — ник найден, но значение вклада читается неоднозначно
  REVIEW — вклад не удалось надёжно определить; Нужен более чёткий скриншот вклада.
❌ Vega — FAIL — недостаточный вклад (меньше 10000)

Статус: ждёт ручной проверки.
Результат агента не начисляет DKP. Решение принимается вручную в Google Sheet.
```

The report demonstrates three paths:

| Observation | Outcome | Meaning |
| --- | --- | --- |
| Known conditions satisfied | Pass | Eligible for human review, not automatically awarded |
| Contribution unreadable | Review | Additional evidence or a human decision is needed |
| Contribution below threshold | Fail | The positive agent recommendation does not override the rule |

All rows initially written by the agent remain pending review in Sheets. These recommendations are distinct from the administrator's final ledger status. Schema validation cannot establish whether a screenshot observation is true; a person still reviews the evidence.

## Balance before and after a manual decision

The following two displays use synthetic values representing Sheet reads before and after approval. They are **not a live transaction** and the script does not execute spreadsheet formulas.

Before:

```text
DemoMain
Период: Декабрь 2026
Участие: ✅ участвует

КМы: 300
Ученики: 0
Герой: 0
Прочее: 0
Всего: 300
```

After:

```text
DemoMain
Период: Декабрь 2026
Участие: ✅ участвует

КМы: 300
Ученики: 10
Герой: 0
Прочее: 0
Всего: 310
```

The bot displays the ledger's values. It does not create an independent points balance in SQLite.

## Reproduce and inspect

From the repository root, with Python 3.12+ and `uv` installed:

```bash
uv sync --frozen
uv run python scripts/demo_case.py
```

Compare the result with [the committed output](demo-output.txt). No credentials or external services are required.

| Evidence | Source |
| --- | --- |
| Demo fixtures and calls into real code | [scripts/demo_case.py](../../scripts/demo_case.py) |
| Registration card and approval buttons | [Registration handlers](../../app/registration/handlers.py) |
| Name normalization | [DKP domain](../../app/modules/dkp/domain.py) |
| Agent-response validation | [Verification service](../../app/modules/dkp/verification.py) |
| Report output | [Verification worker](../../app/workers/krp_verify.py) |
| Balance display | [DKP handlers](../../app/modules/dkp/handlers.py) |
| Workflow tests with isolated external boundaries | [End-to-end tests](../../tests/test_end_to_end.py) |

For live setup and operational limits, see the [operations guide](../operations.ru.md). For adapting the workflow to a client project, see [the service scope](../../README.md#commission-a-similar-workflow).
