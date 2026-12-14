"""Read-only award snapshots; identities are independent of Sheet row positions."""

import json
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal

from app.modules.dkp.domain import normalize_nickname

from .models import MissingPeriod, SheetsConfigurationError

KM_HEADERS = (
    "ID КМ", "Дата", "Тип КМ", "Основа", "КП", "ПЛ", "Окон",
    "Персонажи со скрина", "Источник / скрин", "Кто прислал", "Статус",
    "Живых в КП", "DKP", "Комментарий", "Доп. основы",
)
AWARD_QUEUE_HEADERS = ("ID начисления", "Дата", "Тип начисления") + KM_HEADERS[3:]
KM_QUEUE_FORMATS = (
    ("Очередь начислений", AWARD_QUEUE_HEADERS),
    ("КМ Очередь", KM_HEADERS),
)
STATUSES = {"На проверке", "Подтверждено", "Отклонено"}
MONTH_NAMES = (
    "Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
    "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь",
)
_MISSING = object()


@dataclass(frozen=True)
class AwardSnapshot:
    source: str
    source_id: str
    recipient_main: str
    occurred_on: date
    amount: Decimal
    status: str
    label: str
    student_nickname: str = ""

    @property
    def key(self) -> str:
        identity = self.student_nickname if self.source == "krp" else self.recipient_main
        return json.dumps([self.source, self.source_id, normalize_nickname(identity)],
                          ensure_ascii=False, separators=(",", ":"))

    @property
    def period_start(self) -> date:
        return self.occurred_on.replace(day=1)


def _value(cell: dict):
    entered = cell.get("userEnteredValue", {})
    # Literal edits can be newer than effectiveValue; formulas require their
    # actual computed value and must not be interpreted or recomputed locally.
    value = cell.get("effectiveValue", {}) if "formulaValue" in entered else entered
    if not value and not entered:
        value = cell.get("effectiveValue", {})
    if "errorValue" in value:
        raise SheetsConfigurationError("Ошибка формулы в данных начисления DKP.")
    for key in ("stringValue", "numberValue", "boolValue"):
        if key in value:
            return value[key]
    return _MISSING if "formulaValue" in entered else ""


def _at(row, index):
    return _value(row[index]) if index < len(row) else ""


def _text(value, field: str, limit: int):
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > limit:
        raise SheetsConfigurationError(f"Некорректное поле начисления DKP: {field}.")
    text = value.strip()
    if any(ord(c) < 32 or ord(c) == 127 for c in text):
        raise SheetsConfigurationError(f"Управляющие символы в поле начисления DKP: {field}.")
    return text


def _nickname(value, field):
    result = _text(value, field, 128)
    try:
        normalize_nickname(result)
    except ValueError as exc:
        raise SheetsConfigurationError(f"Некорректный ник в поле начисления DKP: {field}.") from exc
    return result


async def _grid_rows(service, title: str, first: int, last: int, width: int):
    from .service import sheet_range

    rows = []
    for begin in range(first, last + 1, 1000):
        end = min(begin + 999, last)
        result = await service.transport.request("GET", "", params={
            "ranges": sheet_range(title, f"A{begin}:{chr(64 + width)}{end}"),
            "includeGridData": "true",
            "fields": "sheets(properties.title,data(startRow,startColumn,rowData.values(userEnteredValue,effectiveValue)))",
        })
        matching = [s for s in result.get("sheets", []) if s.get("properties", {}).get("title") == title]
        if len(matching) != 1 or not matching[0].get("data"):
            raise SheetsConfigurationError("Неполный ответ Google Sheets при чтении начислений.")
        block = [[] for _ in range(begin, end + 1)]
        occupied = set()
        for grid in matching[0]["data"]:
            start = grid.get("startRow", 0)
            if grid.get("startColumn", 0) != 0 or not begin - 1 <= start < end:
                raise SheetsConfigurationError("Неожиданные границы данных начислений Google Sheets.")
            for offset, row in enumerate(grid.get("rowData", [])):
                position = start + offset - (begin - 1)
                if position in occupied or not 0 <= position < len(block):
                    raise SheetsConfigurationError("Перекрытие диапазонов начислений Google Sheets.")
                occupied.add(position)
                block[position] = row.get("values", [])[:width]
        rows.extend(block)
    return rows


async def get_award_snapshot(service, source: str) -> list[AwardSnapshot]:
    from .service import QUEUE_HEADERS, _date, _number

    if source not in {"krp", "km"}:
        raise ValueError("Unknown award source")
    metadata = await service._metadata()
    if source == "krp":
        title, headers = "КРП Очередь", QUEUE_HEADERS
    else:
        queues = [(title, headers) for title, headers in KM_QUEUE_FORMATS if title in metadata]
        if len(queues) > 1:
            raise SheetsConfigurationError("Найдены оба листа очереди начислений. Нужен один источник начислений.")
        title, headers = queues[0] if queues else KM_QUEUE_FORMATS[0]
    properties = metadata.get(title, {}).get("gridProperties", {})
    count = properties.get("rowCount", 0)
    if count < 1 or properties.get("columnCount", 0) < len(headers):
        raise SheetsConfigurationError(f"Лист «{title}» отсутствует или имеет неполный формат.")
    rows = await _grid_rows(service, title, 1, count, len(headers))
    if tuple(_at(rows[0], i) for i in range(len(headers))) != headers:
        raise SheetsConfigurationError(f"Изменены заголовки листа «{title}».")
    result = []
    keys = set()
    for row in rows[1:]:
        # Formula-only prepared rows contain no identity/date in A:D.
        if all(_at(row, i) in (None, "") for i in range(4)):
            continue
        source_id = _text(_at(row, 0), "ID", 256)
        recipient = _nickname(_at(row, 2 if source == "krp" else 3), "получатель")
        student = _nickname(_at(row, 3), "ученик") if source == "krp" else ""
        label = "Ученики" if source == "krp" else _text(_at(row, 2), "тип начисления", 128)
        status = _at(row, 8 if source == "krp" else 10)
        if status not in STATUSES:
            raise SheetsConfigurationError(f"Неизвестный статус начисления в «{title}».")
        occurred_on = _date(_at(row, 1))
        amount = _number(_at(row, 10 if source == "krp" else 12), blank_zero=False)
        if amount < 0:
            raise SheetsConfigurationError("Отрицательная сумма начисления DKP в очереди.")
        if status != "Подтверждено" and amount != 0:
            raise SheetsConfigurationError("Статус и рассчитанная сумма DKP ещё не согласованы.")
        item = AwardSnapshot(source, source_id, recipient, occurred_on, amount, status, label, student)
        if item.key in keys:
            raise SheetsConfigurationError(f"Повторяется идентификатор начисления в «{title}».")
        keys.add(item.key)
        result.append(item)
    return result


async def get_award_total(service, recipient_main: str, period_start: date) -> tuple[str, Decimal | None, Decimal | None]:
    from .service import _monthly_payout, _number

    month = period_start.replace(day=1)
    fallback_label = f"{MONTH_NAMES[month.month - 1]} {month.year}"
    try:
        # Explicitly ignore active_sheet and today's roster: late approvals and
        # corrections belong to their original calendar month.
        period = await service._resolve_period(None, at=datetime.combine(month, time(12), service.timezone))
    except MissingPeriod:
        return fallback_label, None, None
    normalized = normalize_nickname(recipient_main)
    if normalized not in {normalize_nickname(name) for name in period.roster}:
        return period.title, None, None
    rows = await _grid_rows(service, period.title, 1, period.roster_end_row, 9)
    matching = [r for r in rows[period.roster_start_row - 1:]
                if isinstance(_at(r, 0), str) and _at(r, 0).strip()
                and normalize_nickname(_at(r, 0)) == normalized]
    if len(matching) != 1:
        raise SheetsConfigurationError("Состав изменился во время чтения общего DKP.")
    total = _number(_at(matching[0], 7), blank_zero=False)
    try:
        payout = _at(matching[0], 8)
        sales = _at(rows[0], 1)
        estimate = None if _MISSING in (sales, payout) else _monthly_payout(sales, payout)
    except SheetsConfigurationError:
        # An unavailable estimate must not block delivery of confirmed DKP.
        estimate = None
    return period.title, total, estimate
