"""Small DKP value helpers shared by storage, Telegram and integrations."""

import unicodedata

CLAN_NAME = "BlackWood"
MIN_CONTRIBUTION = 10_000


def normalize_nickname(value: str) -> str:
    """Preserve user spelling elsewhere; never transliterate or merge homoglyphs."""
    normalized = unicodedata.normalize("NFKC", value.strip()).casefold()
    if not normalized:
        raise ValueError("Ник не может быть пустым.")
    if len(normalized) > 64:
        raise ValueError("Ник не должен быть длиннее 64 символов.")
    if any(unicodedata.category(char).startswith("C") for char in normalized):
        raise ValueError("Ник содержит управляющие или невидимые символы.")
    return normalized


def parse_nicknames(value: str) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for part in value.split(","):
        nickname = part.strip()
        if not nickname:
            continue
        key = normalize_nickname(nickname)
        if key not in seen:
            seen.add(key)
            result.append(nickname)
    if not result:
        raise ValueError("Напишите хотя бы один ник ученика.")
    if len(result) > 50:
        raise ValueError("В одной заявке можно указать до 50 учеников.")
    return result
