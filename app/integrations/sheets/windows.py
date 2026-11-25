"""Window registrations in the owner row of the clan roster.

Existing owners only change column D. New owners occupy an unused row using
A/D/E, without changing CP/PL or the frozen DKP roster. The caller holds
windows-sheet.lock across processes; GoogleSheetsService serializes locally.
Google Sheets has no compare-and-swap against simultaneous manual edits.
"""

import hashlib
import json
import re
from dataclasses import dataclass

from app.modules.dkp.domain import normalize_nickname

from .models import SheetsConfigurationError, SheetsUnavailable

WINDOWS_TITLE = "Окна"
WINDOWS_HEADERS = ("Основа", "КП", "ПЛ", "Окна", "Статус", "Примечания")


@dataclass(frozen=True)
class WindowRegistrationResult:
    added: list[str]
    already_registered: list[str]
    conflicts: dict[str, str]


@dataclass(frozen=True)
class WindowList:
    main_character: str
    windows: list[str]
    revision: str


@dataclass(frozen=True)
class _WindowRow:
    number: int
    main: str
    windows: str
    has_formula: bool
    status_empty: bool
    is_new: bool = False


@dataclass(frozen=True)
class _WindowSnapshot:
    rows: list[_WindowRow]
    empty_rows: list[int]


def _value(cell: dict):
    # Registry inputs are literals. effectiveValue may lag behind a completed
    # API write, so prefer the actual entered value when checking duplicates.
    entered = cell.get("userEnteredValue", {})
    # Missing userEnteredValue means a cleared cell, not permission to revive
    # its former effectiveValue. Only actual formulas need their computed value.
    value = cell.get("effectiveValue", {}) if "formulaValue" in entered else entered
    if "errorValue" in value:
        raise SheetsConfigurationError("В листе «Окна» обнаружена ошибка формулы.")
    return next((value[key] for key in ("stringValue", "numberValue", "boolValue") if key in value), "")


def _names(value: str) -> list[str]:
    return [name.strip() for name in re.split(r"[,\r\n]+", value) if name.strip()]


def _empty_input(cell: dict) -> bool:
    entered = cell.get("userEnteredValue", {})
    return not entered or entered == {"stringValue": ""}


def _unused_row(cells: list[dict]) -> bool:
    for column, cell in enumerate(cells):
        if column == 2 and cell.get("userEnteredValue") == {"boolValue": False}:
            continue
        if not _empty_input(cell):
            return False
    return True


async def _snapshot(service) -> _WindowSnapshot:
    metadata = await service._metadata()
    if WINDOWS_TITLE not in metadata:
        raise SheetsConfigurationError("Лист «Окна» не найден.")
    grid = metadata[WINDOWS_TITLE]["gridProperties"]
    if grid.get("columnCount", 0) < len(WINDOWS_HEADERS) or grid.get("rowCount", 0) < 1:
        raise SheetsConfigurationError("Изменился формат листа «Окна».")
    result, empty_rows = [], []
    header = None
    last_column = chr(ord("A") + min(grid["columnCount"], 8) - 1)
    for first in range(1, grid["rowCount"] + 1, 1000):
        last = min(first + 999, grid["rowCount"])
        response = await service.transport.request(
            "GET", "", params={
                "ranges": f"'{WINDOWS_TITLE}'!A{first}:{last_column}{last}",
                "includeGridData": "true",
                "fields": "sheets(data(startRow,startColumn,rowData(values(userEnteredValue,effectiveValue))))",
            },
        )
        sheets = response.get("sheets", [])
        if len(sheets) != 1 or len(sheets[0].get("data", [])) != 1:
            raise SheetsConfigurationError("Google Sheets вернул неполные данные листа «Окна».")
        if sheets[0]["data"][0].get("startRow", 0) != first - 1:
            raise SheetsConfigurationError("Google Sheets вернул неверный диапазон листа «Окна».")
        returned = set()
        for sheet in sheets:
            for block in sheet.get("data", []):
                if block.get("startColumn", 0) != 0:
                    raise SheetsConfigurationError("Google Sheets вернул неверный диапазон листа «Окна».")
                for offset, row in enumerate(block.get("rowData", [])):
                    number = block.get("startRow", 0) + offset + 1
                    if not first <= number <= last:
                        raise SheetsConfigurationError("Google Sheets вернул неверные строки листа «Окна».")
                    if number in returned:
                        raise SheetsConfigurationError("Google Sheets вернул повторяющиеся строки листа «Окна».")
                    returned.add(number)
                    cells = row.get("values", [])
                    if number == 1:
                        header = tuple(_value(cell) for cell in cells[:6])
                        continue
                    main = _value(cells[0]) if cells else ""
                    window_cell = cells[3] if len(cells) > 3 else {}
                    windows = _value(window_cell)
                    if not isinstance(main, str) or not isinstance(windows, str):
                        raise SheetsConfigurationError("В колонках «Основа» и «Окна» ожидаются ники текстом.")
                    if not main.strip():
                        if windows.strip():
                            raise SheetsConfigurationError("В листе «Окна» есть окна без указанной основы.")
                        if _unused_row(cells):
                            empty_rows.append(number)
                        continue
                    status_cell = cells[4] if len(cells) > 4 else {}
                    result.append(_WindowRow(
                        number, main.strip(), windows,
                        "formulaValue" in window_cell.get("userEnteredValue", {}),
                        _empty_input(status_cell),
                    ))
        # GridData omits trailing empty rows even when they are inside bounds.
        empty_rows.extend(number for number in range(max(first, 2), last + 1) if number not in returned)
    if header != WINDOWS_HEADERS:
        raise SheetsConfigurationError("Заголовки листа «Окна» отличаются от ожидаемого формата.")
    return _WindowSnapshot(result, sorted(empty_rows))


def _find_owner(snapshot: _WindowSnapshot, main_character: str) -> _WindowRow | None:
    owner_key = normalize_nickname(main_character)
    matching = [row for row in snapshot.rows if normalize_nickname(row.main) == owner_key]
    if len(matching) > 1:
        raise SheetsConfigurationError("В листе «Окна» несколько строк одной основы. Обратитесь к КЛ.")
    owner = matching[0] if matching else None
    if owner and owner.has_formula:
        raise SheetsConfigurationError("Ячейка окон содержит формулу. Для работы с окнами обратитесь к КЛ.")
    return owner


def _revision(main_character: str, owner: _WindowRow | None) -> str:
    # Rows can move after a manual sort. Identity and stale-view detection use
    # the bound owner and the actual input cell, never its current coordinates.
    value = [normalize_nickname(main_character), owner.windows if owner else ""]
    return hashlib.sha256(json.dumps(value, ensure_ascii=False).encode("utf-8")).hexdigest()


async def get_windows(service, main_character: str) -> WindowList:
    main_character = main_character.strip()
    owner = _find_owner(await _snapshot(service), main_character)
    names = {}
    for name in _names(owner.windows if owner else ""):
        names.setdefault(normalize_nickname(name), name)
    return WindowList(owner.main if owner else main_character, list(names.values()),
                      _revision(main_character, owner))


async def remove_window(service, main_character: str, nickname: str, expected_revision: str) -> bool:
    """Remove one owned name after re-reading Sheets under the caller's write locks."""
    main_character = main_character.strip()
    key = normalize_nickname(nickname)
    owner = _find_owner(await _snapshot(service), main_character)
    for attempt in range(2):
        names = _names(owner.windows if owner else "")
        remaining = [name for name in names if normalize_nickname(name) != key]
        if len(remaining) == len(names):
            # Includes a missing owner; do not create or erase any row for a
            # repeated callback whose requested name is already gone.
            return attempt > 0
        if _revision(main_character, owner) != expected_revision:
            raise ValueError("Список окон изменился. Откройте «Мои окна» заново и повторите удаление.")
        assert owner is not None
        try:
            await service._batch_write([
                {"range": f"'{WINDOWS_TITLE}'!D{owner.number}", "values": [["\n".join(remaining)]]},
            ])
        except SheetsUnavailable:
            # The request may have applied. Re-locate the owner before deciding
            # whether to retry; stale coordinates could now belong to a player
            # whose row moved during manual sorting.
            owner = _find_owner(await _snapshot(service), main_character)
            if not any(normalize_nickname(name) == key for name in _names(owner.windows if owner else "")):
                return True
            if _revision(main_character, owner) != expected_revision:
                raise ValueError("Список окон изменился. Откройте «Мои окна» заново и повторите удаление.")
            if attempt == 1:
                raise
        else:
            return True
    raise AssertionError("Unreachable window removal retry state")


def _plan(snapshot: _WindowSnapshot, main_character: str, nicknames: list[str]):
    rows = snapshot.rows
    owner_key = normalize_nickname(main_character)
    owner = _find_owner(snapshot, main_character)
    mains = {normalize_nickname(row.main): row.main for row in rows}
    mains.setdefault(owner_key, main_character)
    occupied: dict[str, list[str]] = {}
    for row in rows:
        for name in _names(row.windows):
            occupied.setdefault(normalize_nickname(name), []).append(row.main)
    if owner is None and owner_key in occupied:
        raise ValueError("Ваша основа уже указана как окно другой основы. "
                         "Обратитесь к КЛ, чтобы уточнить привязку в таблице.")
    added, existing, conflicts = [], [], {}
    for name in nicknames:
        key = normalize_nickname(name)
        other_owner = next((main for main in occupied.get(key, [])
                            if normalize_nickname(main) != owner_key), None)
        if key in mains:
            conflicts[name] = mains[key]
        elif other_owner is not None:
            conflicts[name] = other_owner
        elif key in occupied:
            existing.append(name)
        else:
            added.append(name)
    if owner is None and added:
        if not snapshot.empty_rows:
            raise ValueError("В листе «Окна» нет свободных строк. Попросите КЛ расширить таблицу.")
        owner = _WindowRow(snapshot.empty_rows[0], main_character, "", False, True, is_new=True)
    return owner, WindowRegistrationResult(added, existing, conflicts)


def _result_after_write(result: WindowRegistrationResult, attempted: set[str]) -> WindowRegistrationResult:
    """A lost HTTP response may have committed the exact requested registration."""
    confirmed = [name for name in result.already_registered if normalize_nickname(name) in attempted]
    existing = [name for name in result.already_registered if normalize_nickname(name) not in attempted]
    return WindowRegistrationResult(result.added + confirmed, existing, result.conflicts)


async def register_windows(service, main_character: str, nicknames: list[str]) -> WindowRegistrationResult:
    """Idempotent fixed-cell writes; re-read the roster before retrying a lost write."""
    main_character = main_character.strip()
    normalize_nickname(main_character)
    requested = []
    seen = set()
    for name in nicknames:
        name = name.strip()
        key = normalize_nickname(name)
        if key not in seen:
            seen.add(key)
            requested.append(name)
    if not requested:
        raise ValueError("Напишите хотя бы один ник окна.")

    owner, result = _plan(await _snapshot(service), main_character, requested)
    attempted: set[str] = set()
    creation_started = False
    for attempt in range(2):
        status_pending = owner is not None and creation_started and owner.status_empty
        if not result.added and not status_pending:
            return _result_after_write(result, attempted)
        assert owner is not None
        # Preserve the complete existing cell, including its original spelling
        # and separators. RAW makes input beginning with '=' a literal nickname.
        separator = "" if not owner.windows or owner.windows.endswith(("\n", "\r", ",")) else "\n"
        value = owner.windows + separator + "\n".join(result.added) if result.added else owner.windows
        if len(value) > 50_000:
            raise ValueError("Список окон слишком большой для одной ячейки. Обратитесь к КЛ.")
        attempted.update(normalize_nickname(name) for name in result.added)
        ranges = []
        if owner.is_new:
            creation_started = True
            ranges.append({"range": f"'{WINDOWS_TITLE}'!A{owner.number}", "values": [[main_character]]})
        if result.added:
            ranges.append({"range": f"'{WINDOWS_TITLE}'!D{owner.number}", "values": [[value]]})
        if owner.is_new or status_pending:
            ranges.append({"range": f"'{WINDOWS_TITLE}'!E{owner.number}", "values": [["Активен"]]})
        try:
            await service._batch_write(ranges)
        except SheetsUnavailable:
            owner, result = _plan(await _snapshot(service), main_character, requested)
            status_pending = owner is not None and creation_started and owner.status_empty
            if not result.added and not status_pending:
                return _result_after_write(result, attempted)
            if attempt == 1:
                raise
        else:
            return _result_after_write(result, attempted)
    raise AssertionError("Unreachable window registration retry state")
