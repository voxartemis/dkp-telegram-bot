"""The existing BlackWood sheet is the only financial ledger.

The service writes input cells only. Formula maintenance is a separate,
explicit administrator operation; ordinary processing never approves a row.
Queue writers share the worker's process lock; window registration uses
windows-sheet.lock. Sheets has no row compare-and-swap.
"""

import asyncio
import re
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

from app.modules.dkp.domain import MIN_CONTRIBUTION, normalize_nickname

from .models import (
    MissingPeriod,
    NoActivePeriod,
    Period,
    PlayerDKP,
    PlayerNotEligible,
    QueueCapacityError,
    QueueRecord,
    QueueRow,
    SheetRules,
    SheetsConfigurationError,
    SheetsUnavailable,
)
from .transport import GoogleSheetsTransport, SheetsTransport
from .windows import WindowList, WindowRegistrationResult, get_windows, register_windows, remove_window

QUEUE_TITLE = "КРП Очередь"
QUEUE_HEADERS = (
    "ID заявки", "Дата", "Кому начислить DKP", "Персонаж КРП", "Вклад КРП",
    "Получатель в DKP", "Источник / скрин", "Кто прислал", "Статус",
    "Проверка", "DKP", "Комментарий",
)
MONTH_HEADERS = (
    "Основа", "КП", "DKP за КМ", "DKP за КРП", "Рекруты", "Герой",
    "Прочее DKP", "Всего DKP", "Выплата",
)
# Historical sheets retain the old label at the same fixed column position.
LEGACY_MONTH_HEADERS = MONTH_HEADERS[:6] + ("Ручное DKP",) + MONTH_HEADERS[7:]
GOOGLE_EPOCH = date(1899, 12, 30)
INPUT_COLUMNS = (0, 1, 2, 3, 4, 6, 7, 8, 11)


def sheet_range(title: str, cells: str) -> str:
    return "'" + title.replace("'", "''") + "'!" + cells


def _cell(row, index):
    return row[index] if index < len(row) else ""


def _number(value, *, blank_zero=True) -> Decimal:
    if value in (None, "") and blank_zero:
        return Decimal(0)
    if isinstance(value, bool):
        raise SheetsConfigurationError("В числовой DKP-колонке обнаружен checkbox.")
    try:
        result = Decimal(str(value).replace("\u00a0", "").replace(" ", "").replace(",", "."))
    except InvalidOperation:
        raise SheetsConfigurationError("В таблице обнаружено нечисловое значение или ошибка формулы.") from None
    if not result.is_finite():
        raise SheetsConfigurationError("В таблице обнаружено неконечное число.")
    return result


def _monthly_payout(sales, payout) -> Decimal | None:
    # B1 feeds the monthly formulas. I can evaluate to zero before sales are entered.
    if sales in (None, "") or payout in (None, ""):
        return None
    return _number(payout, blank_zero=False)


def _date(value) -> date:
    if isinstance(value, (float, int)) and not isinstance(value, bool):
        try:
            return GOOGLE_EPOCH + timedelta(days=int(value))
        except (OverflowError, ValueError):
            pass
    if isinstance(value, str):
        for pattern in ("%Y-%m-%d", "%d.%m.%Y", "%m/%d/%Y"):
            try:
                return datetime.strptime(value, pattern).date()
            except ValueError:
                pass
    raise SheetsConfigurationError("Поле «Начало месяца» должно содержать дату Google Sheets.")


def _month_end(start: date) -> date:
    """Return the exclusive calendar-month boundary, never a rolling month."""
    year, month = (start.year + 1, 1) if start.month == 12 else (start.year, start.month + 1)
    return date(year, month, 1)


def _find_header(rows):
    for i, row in enumerate(rows):
        if tuple(row[:len(MONTH_HEADERS)]) in (MONTH_HEADERS, LEGACY_MONTH_HEADERS):
            return i
    return None


def _find_label(rows, label):
    for row in rows:
        for index, value in enumerate(row):
            if value == label:
                return _cell(row, index + 1)
    return None


def _key(submission_id, nickname):
    return (str(submission_id), normalize_nickname(str(nickname)))


def _canonical_formula(formula: str) -> str:
    """Compare locale separators without changing string or sheet literals.

    Google may return argument separators as semicolons for ru_RU. Only that
    spelling difference is accepted; financial expressions remain whitelisted.
    Doubled quotes escape a quote inside both strings and quoted sheet names.
    """
    result = []
    quote = None
    index = 0
    while index < len(formula):
        character = formula[index]
        if quote is not None:
            result.append(character)
            if character == quote:
                if index + 1 < len(formula) and formula[index + 1] == quote:
                    result.append(formula[index + 1])
                    index += 1
                else:
                    quote = None
        elif character in ('"', "'"):
            quote = character
            result.append(character)
        else:
            result.append("," if character == ";" else character)
        index += 1
    return "".join(result)


def _same_formula(actual, expected: str) -> bool:
    return isinstance(actual, str) and _canonical_formula(actual) == _canonical_formula(expected)


class GoogleSheetsService:
    def __init__(
        self, spreadsheet_id: str, credentials_file: str | Path | None = None,
        active_sheet: str | None = None, timezone: str = "Asia/Yekaterinburg",
        transport: SheetsTransport | None = None,
    ):
        if not transport and not credentials_file:
            raise SheetsConfigurationError("Укажите GOOGLE_CREDENTIALS_FILE: путь к service account JSON.")
        self.transport = transport or GoogleSheetsTransport(spreadsheet_id, credentials_file)
        self.active_sheet = active_sheet
        self.timezone = ZoneInfo(timezone)
        self._write_lock = asyncio.Lock()

    async def close(self):
        await self.transport.close()

    async def _metadata(self):
        result = await self.transport.request(
            "GET", "", params={"fields": "sheets.properties(sheetId,title,gridProperties(rowCount,columnCount))"},
        )
        return {s["properties"]["title"]: s["properties"] for s in result.get("sheets", [])}

    async def _values(self, title, cells, *, formulas=False):
        result = await self.transport.request(
            "GET", "/values/" + quote(sheet_range(title, cells), safe=""),
            params={"valueRenderOption": "FORMULA" if formulas else "UNFORMATTED_VALUE",
                    "dateTimeRenderOption": "SERIAL_NUMBER"},
        )
        return result.get("values", [])

    async def _batch_write(self, ranges, *, formulas=False):
        if ranges:
            await self.transport.request(
                "POST", "/values:batchUpdate",
                json={"valueInputOption": "USER_ENTERED" if formulas else "RAW", "data": ranges},
            )

    async def register_windows(self, main_character: str, nicknames: list[str]) -> WindowRegistrationResult:
        """Caller holds windows-sheet.lock; registration preserves existing owner metadata."""
        async with self._write_lock:
            return await register_windows(self, main_character, nicknames)

    async def get_windows(self, main_character: str) -> WindowList:
        return await get_windows(self, main_character)

    async def remove_window(self, main_character: str, nickname: str, expected_revision: str) -> bool:
        """Caller holds windows-sheet.lock across processes, shared with registrations."""
        async with self._write_lock:
            return await remove_window(self, main_character, nickname, expected_revision)

    async def get_active_period(self) -> Period:
        return await self._resolve_period(self.active_sheet)

    async def get_award_snapshot(self, source: str):
        from .awards import get_award_snapshot

        return await get_award_snapshot(self, source)

    async def get_award_total(self, recipient_main: str, period_start: date) -> tuple[str, Decimal | None, Decimal | None]:
        from .awards import get_award_total

        return await get_award_total(self, recipient_main, period_start)

    async def get_period_at(self, when: datetime) -> Period:
        """Resolve the immutable financial period of a timestamped Telegram event.

        A delayed handler must not silently assign a message sent just before
        the boundary to the next period. The same explicit config override as
        current-period reads applies, but must contain the event date.
        """
        if when.tzinfo is None or when.utcoffset() is None:
            raise SheetsConfigurationError("Дата события должна содержать часовой пояс.")
        return await self._resolve_period(self.active_sheet, at=when)

    async def get_period(self, title: str) -> Period:
        """Read a submission's original period without changing global config."""
        return await self._resolve_period(title, allow_outside_period=True)

    async def _resolve_period(
        self, requested_title: str | None, *, at: datetime | None = None, allow_outside_period: bool = False,
    ) -> Period:
        metadata = await self._metadata()
        if requested_title and requested_title not in metadata:
            raise NoActivePeriod("Указанный DKP-лист не найден в Google Sheet.")
        today = (at.astimezone(self.timezone) if at is not None else datetime.now(self.timezone)).date()
        candidates = []
        for title, properties in metadata.items():
            if requested_title and title != requested_title:
                continue
            grid = properties.get("gridProperties", {})
            if grid.get("columnCount", 0) < len(MONTH_HEADERS):
                continue
            top = await self._values(title, f"A1:L{min(30, grid['rowCount'])}" if grid['columnCount'] >= 12
                                     else f"A1:I{min(30, grid['rowCount'])}")
            header = _find_header(top)
            start_value = _find_label(top[:header] if header is not None else top, "Начало месяца")
            if header is None or start_value is None:
                if requested_title:
                    raise NoActivePeriod("Выбранный лист не содержит «Начало месяца» и заголовков DKP.")
                continue
            # The field identifies a calendar month. A historical launch date
            # such as 18 November must not extend November into December.
            start = _date(start_value).replace(day=1)
            end = _month_end(start)
            if allow_outside_period or start <= today < end:
                candidates.append((start, title, end, header, grid["rowCount"]))
        if not candidates:
            if requested_title:
                raise MissingPeriod("Указанный DKP-лист не соответствует календарному месяцу проверяемой даты.")
            raise MissingPeriod("Нет действующего месячного DKP-листа. Проверьте «Начало месяца» или DKP_ACTIVE_SHEET.")
        candidates.sort(reverse=True)
        if len(candidates) > 1 and candidates[0][0] == candidates[1][0]:
            raise NoActivePeriod("Несколько DKP-листов с одной датой начала. Укажите DKP_ACTIVE_SHEET.")
        start, title, end, header, row_count = candidates[0]
        roster = []
        roster_end = header + 1
        for first in range(header + 2, row_count + 1, 1000):
            values = await self._values(title, f"A{first}:A{min(first + 999, row_count)}")
            for offset, row in enumerate(values):
                if row and str(row[0]).strip():
                    roster.append(str(row[0]).strip())
                    roster_end = first + offset
        keys = [normalize_nickname(name) for name in roster]
        if len(keys) != len(set(keys)):
            raise SheetsConfigurationError("В замороженном DKP-составе есть дубли основ.")
        return Period(title=title, start=start, end=end, roster=tuple(roster),
                      roster_start_row=header + 2, roster_end_row=roster_end)

    async def get_roster(self, period: Period | None = None) -> tuple[str, ...]:
        return (period or await self.get_active_period()).roster

    async def get_rules(self) -> SheetRules:
        metadata = await self._metadata()
        if "Правила" not in metadata:
            raise SheetsConfigurationError("Лист «Правила» не найден.")
        grid = metadata["Правила"]["gridProperties"]
        rows = await self._values("Правила", f"A1:B{min(100, grid['rowCount'])}")
        values = {str(row[0]): _cell(row, 1) for row in rows if row}
        required = ("КРП за заявку", "DKP за КРП", "DKP за героя")
        if any(key not in values for key in required):
            raise SheetsConfigurationError("В «Правила» отсутствуют ставки КРП/героя.")
        threshold = _number(values[required[0]])
        if threshold != MIN_CONTRIBUTION:
            raise SheetsConfigurationError(
                f"Порог КРП в Google Sheet отличается от обязательного {MIN_CONTRIBUTION}."
            )
        return SheetRules(MIN_CONTRIBUTION, _number(values[required[1]]), _number(values[required[2]]))

    async def get_player_dkp(self, main_character: str, *, period: Period | None = None) -> PlayerDKP:
        period = period or await self.get_active_period()
        normalized = normalize_nickname(main_character)
        if normalized not in {normalize_nickname(name) for name in period.roster}:
            raise PlayerNotEligible("Вы не участвуете в распределении DKP текущего месяца.")
        metadata = await self._metadata()
        count = metadata[period.title]["gridProperties"]["rowCount"]
        rows = []
        for first in range(1, count + 1, 1000):
            rows.extend(await self._values(period.title, f"A{first}:I{min(first + 999, count)}"))
        header = _find_header(rows)
        if header is None:
            raise SheetsConfigurationError("Изменился формат месячного DKP-листа.")
        matching = [row for row in rows[header + 1:]
                    if row and str(row[0]).strip()
                    and normalize_nickname(str(row[0])) == normalized]
        if len(matching) != 1:
            raise PlayerNotEligible("Состав изменился во время чтения. Повторите запрос.")
        row = matching[0]
        hero_value = _cell(row, 5)
        # New monthly sheets contain the awarded DKP itself. Only actual legacy
        # checkboxes use the rule rate; numeric 0/1 must never act like booleans.
        if isinstance(hero_value, bool):
            hero = (await self.get_rules()).hero_dkp if hero_value else Decimal(0)
        else:
            hero = _number(hero_value)
        if hero < 0:
            raise SheetsConfigurationError("В колонке «Герой» обнаружено отрицательное начисление DKP.")
        return PlayerDKP(
            main_character=str(row[0]), period=period,
            km=_number(_cell(row, 2)), krp=_number(_cell(row, 3)),
            manual=_number(_cell(row, 6)), hero=hero,
            total=_number(_cell(row, 7)),
            payout=_monthly_payout(_cell(rows[0], 1), _cell(row, 8)),
            recruits=_number(_cell(row, 4)),
        )

    async def _queue_snapshot(self):
        metadata = await self._metadata()
        if QUEUE_TITLE not in metadata:
            raise SheetsConfigurationError("Лист «КРП Очередь» не найден.")
        grid = metadata[QUEUE_TITLE]["gridProperties"]
        if grid["columnCount"] < 12:
            raise SheetsConfigurationError("В «КРП Очередь» отсутствуют обязательные колонки.")
        capacity = min(grid["rowCount"], 500)
        rows = await self._values(QUEUE_TITLE, f"A1:L{capacity}", formulas=True)
        if not rows or tuple(rows[0][:12]) != QUEUE_HEADERS:
            raise SheetsConfigurationError("Заголовки «КРП Очередь» отличаются от настроенного формата.")
        rows.extend([] for _ in range(capacity - len(rows)))
        return rows

    async def get_student_registry(self) -> list[QueueRecord]:
        rows = await self._queue_snapshot()
        result = []
        for number, row in enumerate(rows[1:], 2):
            if _cell(row, 3):
                result.append(QueueRecord(
                    submission_id=str(_cell(row, 0)), nickname=str(_cell(row, 3)),
                    status=str(_cell(row, 8)), recipient_main=str(_cell(row, 2)), row_number=number,
                ))
        return result

    async def get_queue_decisions(self) -> list[QueueRecord]:
        return await self.get_student_registry()

    @staticmethod
    def _old_check_formula(number):
        n = number
        return (f'=IF(D{n}="","",IF(F{n}<>"ДА","НЕТ В DKP",IF((COUNTIFS($D$2:$D$500,D{n},'
                f'$I$2:$I$500,"Подтверждено")-IF(I{n}="Подтверждено",1,0))>0,"УЖЕ ЗАСЧИТАН",'
                f'IF(COUNTIF($D$2:D{n},D{n})>1,"ДУБЛЬ В ОЧЕРЕДИ","ОК"))))')

    @staticmethod
    def _new_check_formula(number):
        n = number
        return (f'=IF(D{n}="","",IF(F{n}<>"ДА","НЕТ В DKP",IF((COUNTIFS($D$2:$D$500,D{n},'
                f'$I$2:$I$500,"Подтверждено")-IF(I{n}="Подтверждено",1,0))>0,"УЖЕ ЗАСЧИТАН",'
                f'IF(COUNTIFS($D$2:D{n},D{n},$I$2:I{n},"<>Отклонено")>1,"ДУБЛЬ В ОЧЕРЕДИ","ОК"))))')

    @staticmethod
    def _recipient_formula(number, period, last_row=200):
        n = number
        title = period.title.replace("'", "''")
        return f'=IF(C{n}="","",IF(COUNTIF(\'{title}\'!$A$9:$A${last_row},C{n})>0,"ДА","НЕТ"))'

    @staticmethod
    def _recipient_reference(formula, number):
        n = number
        pattern = (rf'^=IF\(C{n}="","",IF\(COUNTIF\(\'((?:[^\']|\'\')+)\'!'
                   rf'\$A\$(\d+):\$A\$(\d+),C{n}\)>0,"ДА","НЕТ"\)\)$')
        match = re.fullmatch(pattern, _canonical_formula(str(formula)))
        return (match[1].replace("''", "'"), int(match[2]), int(match[3])) if match else None

    @staticmethod
    def _blank(row):
        return all(_cell(row, column) in (None, "") for column in INPUT_COLUMNS)

    async def ensure_queue_rows(self, queue_rows: list[QueueRow]) -> None:
        """Idempotently populate existing, formula-ready slots, never append.

        An existing key is immutable here, including its manual status. To
        change evidence after export an admin reviews the existing row. The
        worker's global lock must span the call to prevent multi-process races.
        """
        if not queue_rows:
            return
        wanted = {_key(row.submission_id, row.nickname): row for row in queue_rows}
        if len(wanted) != len(queue_rows):
            raise SheetsConfigurationError("Повтор ученика внутри данных для экспорта.")
        async with self._write_lock:
            period = await self.get_active_period()
            roster = {normalize_nickname(name) for name in period.roster}
            periods = {period.title: period}
            for item in queue_rows:
                if item.period_title and item.period_title not in periods:
                    periods[item.period_title] = await self.get_period(item.period_title)
            await self.get_rules()
            assigned = {}
            for attempt in range(3):
                snapshot = await self._queue_snapshot()
                existing = {}
                for number, row in enumerate(snapshot[1:], 2):
                    if _cell(row, 0) and _cell(row, 3):
                        key = _key(_cell(row, 0), _cell(row, 3))
                        if key in existing:
                            raise SheetsConfigurationError("В очереди уже есть одинаковые ключи заявка + ученик.")
                        existing[key] = (number, row)
                missing = [(key, row) for key, row in wanted.items() if key not in existing]
                for key in wanted.keys() & existing.keys():
                    old = existing[key][1]
                    if normalize_nickname(str(_cell(old, 2))) != normalize_nickname(wanted[key].recipient_main):
                        raise SheetsConfigurationError("Идемпотентный ключ уже принадлежит другому получателю.")
                if not missing:
                    return
                available = [n for n, row in enumerate(snapshot[1:], 2) if self._blank(row)]
                ranges = []
                clear_ranges = []
                for key, item in missing:
                    if key in assigned:
                        number = assigned[key]
                        if number not in available:
                            raise SheetsConfigurationError("Зарезервированная строка была изменена. Требуется ручная проверка.")
                    else:
                        free = [n for n in available if n not in assigned.values()]
                        if not free:
                            raise QueueCapacityError("КРП Очередь заполнена. Требуется расширить формулы и диапазоны ledger вручную.")
                        number = free[0]
                        assigned[key] = number
                    old = snapshot[number - 1]
                    ledger_period = periods[item.period_title or period.title]
                    self._validate_slot(old, number, ledger_period)
                    submitted_date = item.submitted_at.astimezone(self.timezone).date()
                    # Preserve the actual submission date; moving it to another
                    # financial period would be an accounting policy decision.
                    ledger_date = submitted_date
                    source = item.source or item.submission_id
                    comment = item.comment
                    if not period.start <= ledger_date < period.end:
                        comment = f"Дата подачи вне текущего DKP-периода; требуется ручная проверка периода. {comment}"
                    if normalize_nickname(item.recipient_main) not in roster:
                        comment = f"Получатель отсутствует в текущем DKP-составе. {comment}"
                    if item.contribution is not None and (isinstance(item.contribution, bool) or item.contribution < 0):
                        raise SheetsConfigurationError("Вклад должен быть неотрицательным целым числом.")
                    if item.contribution is None:
                        # RAW "" remains text and may pass a numeric Sheets
                        # comparison; null only skips the cell. Explicitly
                        # clear E in this validated, unused slot first, since
                        # a previous empty-string write looks blank on reads.
                        clear_ranges.append(sheet_range(QUEUE_TITLE, f"E{number}"))
                    ranges.extend([
                        {"range": sheet_range(QUEUE_TITLE, f"A{number}:E{number}"), "values": [[
                            item.submission_id, (ledger_date - GOOGLE_EPOCH).days, item.recipient_main,
                            item.nickname, item.contribution,
                        ]]},
                        {"range": sheet_range(QUEUE_TITLE, f"G{number}:I{number}"), "values": [[
                            source, item.submitted_by, "На проверке",
                        ]]},
                        {"range": sheet_range(QUEUE_TITLE, f"L{number}"), "values": [[comment]]},
                    ])
                try:
                    if clear_ranges:
                        await self.transport.request(
                            "POST", "/values:batchClear", json={"ranges": clear_ranges},
                        )
                    await self._batch_write(ranges)
                except SheetsUnavailable:
                    if attempt == 2:
                        raise
                    await asyncio.sleep(1 + attempt)
                    continue
                # A read after success verifies the durable keys; retries keep
                # the exact assigned slots and always preserve manual statuses.
            final = await self.get_student_registry()
            if not wanted.keys() <= {_key(r.submission_id, r.nickname) for r in final}:
                raise SheetsUnavailable("Не удалось подтвердить запись всех строк КРП.")

    def _validate_slot(self, row, number, period):
        ref = self._recipient_reference(_cell(row, 5), number)
        if (ref is None or ref[0] != period.title or ref[1] != period.roster_start_row
                or (period.roster_end_row is not None and ref[2] < period.roster_end_row)):
            raise SheetsConfigurationError(
                f"Формула F{number} не покрывает состав периода «{period.title}». Запустите sheets doctor/repair."
            )
        if not _same_formula(_cell(row, 9), self._new_check_formula(number)):
            raise SheetsConfigurationError(
                f"Формула J{number} не поддерживает повтор после отклонения. Запустите sheets doctor/repair."
            )
        expected = [
            (f'=IF(A{number}="","",IF(AND(I{number}="Подтверждено",J{number}="ОК",'
             f'{guard}E{number}>=\'Правила\'!$B$3),\'Правила\'!$B$4,0))')
            for guard in ("", f"ISNUMBER(E{number}),")
        ]
        expected.append(
            f'=IF(A{number}="","",IF(ISNUMBER(E{number}),'
            f'IF(AND(I{number}="Подтверждено",J{number}="ОК",'
            f'E{number}>=\'Правила\'!$B$3),\'Правила\'!$B$4,0),0))'
        )
        if not any(_same_formula(_cell(row, 10), formula) for formula in expected):
            raise SheetsConfigurationError(f"Неизвестная финансовая формула K{number}; автоматическая запись остановлена.")

    async def doctor(self, *, period_title: str | None = None) -> list[str]:
        period = await self.get_period(period_title) if period_title else await self.get_active_period()
        await self.get_rules()
        rows = await self._queue_snapshot()
        findings = [f"Активный период: {period.title}, {period.start.isoformat()} — {period.end.isoformat()} (не включая конец).",
                    f"Основ в замороженном составе: {len(period.roster)}."]
        blank = [(n, row) for n, row in enumerate(rows[1:], 2) if self._blank(row)]
        old_checks = sum(_same_formula(_cell(row, 9), self._old_check_formula(n)) for n, row in blank)
        stale_refs = sum((self._recipient_reference(_cell(row, 5), n) or (None,))[0] != period.title for n, row in blank)
        findings.append(f"Свободных строк: {len(blank)}; старых формул повторов: {old_checks}; несовпадающих ссылок на период: {stale_refs}.")
        if blank:
            try:
                self._validate_slot(blank[0][1], blank[0][0], period)
            except SheetsConfigurationError as exc:
                findings.append(str(exc))
            else:
                findings.append("Первая свободная строка готова для экспорта.")
        else:
            findings.append("Нет свободных строк: расширение ledger требует ручной проверки диапазонов формул.")
        return findings

    async def repair_queue_formulas(self, *, apply=False, period_title: str | None = None) -> list[str]:
        """Preview by default. Correct recognized formulas on empty slots only.

        Historical rows and all approval statuses remain untouched. Formula
        changes are never invoked by the submission or verification pipeline.
        """
        async with self._write_lock:
            period = await self.get_period(period_title) if period_title else await self.get_active_period()
            metadata = await self._metadata()
            grid = metadata[period.title]["gridProperties"]
            top = await self._values(period.title, f"A1:I{min(30, grid['rowCount'])}")
            header = _find_header(top)
            if header != 7:
                raise SheetsConfigurationError("Автоматическая корректировка поддерживает месячный состав с 9-й строки.")
            rows = await self._queue_snapshot()
            changes = []
            messages = []
            for n, row in enumerate(rows[1:], 2):
                if not self._blank(row):
                    continue
                formula = _cell(row, 9)
                if _same_formula(formula, self._old_check_formula(n)):
                    changes.append({"range": sheet_range(QUEUE_TITLE, f"J{n}"), "values": [[self._new_check_formula(n)]]})
                elif not _same_formula(formula, self._new_check_formula(n)):
                    messages.append(f"J{n}: неизвестная формула, пропущена.")
                ref = self._recipient_reference(_cell(row, 5), n)
                if ref and ref[1] == 9:
                    if ref[0] != period.title or ref[2] < grid["rowCount"]:
                        changes.append({"range": sheet_range(QUEUE_TITLE, f"F{n}"), "values": [[
                            self._recipient_formula(n, period, max(grid["rowCount"], ref[2]))
                        ]]})
                else:
                    messages.append(f"F{n}: неизвестная формула, пропущена.")
            messages.insert(0, f"{'Изменено' if apply else 'Предпросмотр'}: {len(changes)} формул только в пустых строках.")
            if apply and changes:
                await self._batch_write(changes, formulas=True)
                verified = await self._queue_snapshot()
                for change in changes:
                    cell = change["range"].rsplit("!", 1)[1]
                    column = 5 if cell[0] == "F" else 9
                    if not _same_formula(_cell(verified[int(cell[1:]) - 1], column), change["values"][0][0]):
                        raise SheetsUnavailable(
                            "После maintenance не подтверждены все формулы. Повторите doctor; возможна параллельная ручная правка."
                        )
            return messages
