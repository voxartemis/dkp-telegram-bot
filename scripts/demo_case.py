"""Print reproducible portfolio examples without credentials, network calls or a database.

Run from the repository root: uv run python scripts/demo_case.py
The inputs are synthetic; messages and validation use the application code.
"""

from datetime import date
from decimal import Decimal
from types import SimpleNamespace

from app.integrations.agents.schemas import (
    EvidenceImage,
    StudentVerification,
    VerificationContext,
    VerificationResult,
)
from app.integrations.sheets.models import Period, PlayerDKP
from app.modules.dkp.domain import parse_nicknames
from app.modules.dkp.handlers import format_balance
from app.modules.dkp.service import DKPOverview
from app.modules.dkp.verification import AgentVerificationService
from app.registration.handlers import decision_buttons, registration_card
from app.telegram.menu import main_menu
from app.workers.krp_verify import format_report


def build_demo() -> str:
    sections = []

    def section(title: str, body: str) -> None:
        sections.append(f"## {title}\n\n{body}")

    request = SimpleNamespace(
        id=42,
        user=SimpleNamespace(telegram_username=None, telegram_user_id=100000001),
        telegram_display_name="Demo Player",
        requested_main="DemoMain",
        status="pending",
    )
    buttons = " | ".join(button.text for row in decision_buttons(request.id).inline_keyboard for button in row)
    section("1. Registration / Регистрация", registration_card(request) + "\n\n" + buttons)
    menu = main_menu(is_bound=True)
    section("2. Approved member menu / Меню участника", "\n".join(
        " | ".join(button.text for button in row) for row in menu.keyboard
    ))
    section("3. Input normalization / Нормализация ввода",
            "Input: Orion, ORION, Lyra, Vega\nParsed: " + ", ".join(parse_nicknames("Orion, ORION, Lyra, Vega")))

    context = VerificationContext(
        submission_id="CRP-DEMO-001",
        telegram_user_id=100000001,
        telegram_username=None,
        current_bound_main="DemoMain",
        recipient_main="DemoMain",
        submitted_at="2026-12-10T10:00:00+00:00",
        submission_period="Декабрь 2026",
        active_period="Декабрь 2026",
        submission_period_start="2026-12-01",
        submission_period_end="2027-01-01",
        active_period_start="2026-12-01",
        submission_dkp_roster=["DemoMain"],
        current_dkp_roster=["DemoMain"],
        students=["Orion", "Lyra", "Vega"],
        images=[EvidenceImage(
            image_id=name, telegram_file_id=f"demo-{name}",
            telegram_file_unique_id=f"demo-unique-{name}",
            local_path=f"/synthetic/{name}.png",
        ) for name in ("clan", "contribution")],
        existing_students=[],
    )
    # These are supplied observations, not the result of reading real screenshots.
    students = []
    for nickname, contribution, verdict, comment in (
        ("Orion", 10000, "pass", ""),
        ("Lyra", None, "review", "Нужен более чёткий скриншот вклада."),
        ("Vega", 9000, "pass", ""),
    ):
        students.append(StudentVerification(
            nickname=nickname, found_in_clan_screenshot=True, clan_confirmed=True,
            found_in_contribution_screenshot=True, cycle_contribution=contribution,
            contribution_valid=contribution is not None and contribution >= 10000,
            is_current_dkp_main=False, duplicate=False, result=verdict, comment=comment,
            clan_screenshot_ids=["clan"], contribution_screenshot_ids=["contribution"],
        ))
    supplied = VerificationResult(
        submission_id=context.submission_id, recipient_main="DemoMain",
        recipient_eligible=True, students=students,
    )
    validated = AgentVerificationService.validate(context, supplied)
    section("4. Validated agent report / Отчёт после проверки правил",
            format_report(validated, Decimal(10), period_title=context.submission_period))

    period = Period("Декабрь 2026", date(2026, 12, 1), date(2027, 1, 1), ("DemoMain",))
    for title, krp, total in (
        ("5. Before manual approval / До ручного решения", 0, 300),
        ("6. After manual approval / После ручного решения", 10, 310),
    ):
        # Model values read from a Sheet: this script does not approve or calculate a ledger.
        record = PlayerDKP(
            main_character="DemoMain", period=period, km=Decimal(300),
            krp=Decimal(krp), manual=Decimal(0), hero=Decimal(0),
            total=Decimal(total), payout=None, recruits=Decimal(0),
        )
        section(title, format_balance(DKPOverview("DemoMain", period, record)))
    return (
        "Synthetic demo / Демонстрация на вымышленных данных\n"
        "Real application formatters and validation; no live Telegram, Sheets or vision calls.\n"
        "Сообщения и проверка правил из кода; без обращений к Telegram, Sheets или vision-модели.\n\n"
        + "\n\n".join(sections) + "\n"
    )


if __name__ == "__main__":
    print(build_demo(), end="")
