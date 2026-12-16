"""Remove the source's map promotion from otherwise usable posts."""

import re

_INVISIBLE = "\u200b\ufeff"
_MAP_NAME = (
    r"(?:(?:актуальн\w*|обновл[её]нн\w*|интерактивн\w*)\s+)?карта\s+"
    r"(?:(?:всех|активн\w*|текущ\w*|действующ\w*)\s+)*(?:угроз|опасност)\w*\b"
)
_DASH = r"[-‐‑‒–—―−]"
_MAP_URL = (
    rf"(?<![\w@./-])(?:https?://)?(?:www\.)?radar{_DASH}vrv\.ru"
    r"(?![\w@-]|\.\w)(?:[/?#][^\s<>\[\]{}()«»]*)?"
)
_MAP_PROMO = re.compile(
    rf"(?<!\w)(?:[ \t]*(?:{_DASH}|[|🗺️📍📌🔗👉➡]|\*{{1,2}}))*[ \t]*"
    rf"(?:{_MAP_NAME}(?:\s*[*_»”\]]*\s*{_DASH}?\s*:?\s*[\[(«]?\s*{_MAP_URL}"
    rf"|[ \t]*[*_»”\]]*[ \t]*[.!]?(?=[ \t]*\r?$))"
    rf"|{_MAP_URL})[)\]»”*_]*",
    re.IGNORECASE | re.MULTILINE,
)
_MAP_HEADING = re.compile(
    rf"^[^\w]*(?:(?:постфактум|сводка|инфо)\s*:\s*[^\w]*)?{_MAP_NAME}", re.IGNORECASE
)
_MAP_LINK_LABEL = re.compile(
    rf"(?:{_MAP_NAME}|(?:смотреть|открыть|посмотреть|перейти\s+на)\s+карт[уе]\b"
    r"(?:\s+(?:активных\s+)?(?:угроз|опасностей))?)",
    re.IGNORECASE,
)



_DIRECTORY = re.compile(
    r"\b(?:список|подборка|каталог)\s+(?:(?:отдельных|наших|всех|местных|региональных|городских|резервных)\s+){0,3}"
    r"(?:телеграм[- ]?)?каналов(?:\s+оповещений)?\s+(?:по\s+)?(?:город|регион|област|район)\w*"
    r"|(?:существует\s+|есть\s+)?(?:риск|угроза|возможность)\s+блокировки\s+(?:(?:нашего|основного)\s+){0,2}канала"
    r"|(?:(?:советуем|рекомендуем|просим|обязательно)\s+)?подпи(?:саться|шитесь|сывайтесь)\s+на\s+"
    r"(?:(?:свой|наш|ваш|свои|свой\s+местный)\s+)?(?:город|регион|район|(?:резервный|запасной|региональный|местный)\s+канал)\b"
    r"|(?:выберите|найдите)\s+свой\s+(?:город|регион)\s+(?:в\s+списке|ниже)",
    re.I,
)
_FOLLOWUP = re.compile(
    r"(?:\n|[.!?]\s+)[^\n.!?]{0,100}?(?:[🔴🟢🟡]|\b(?:отбой|отмена|объявлен\w*|действует|сохраняется|тревог\w*|"
    r"эвакуац\w*|укрыти\w*|меры безопасности|ракетная опасность|опасность по|сводка)\b)", re.I,
)


def _directory_span(visible):
    """Mask a subscription block without moving the offsets of later entities."""
    match = _DIRECTORY.search(visible)
    if not match:
        return None
    start = match.start()
    prefix = visible[:start].rstrip(" \t\r\n⚪️📍📡📢📌👇👉🔗➡❗‼|—–-")
    start = len(prefix) if re.search(r"\w", prefix) else 0
    following = _FOLLOWUP.search(visible, match.end())
    return start, following.start() + 1 if following else len(visible)


def is_map_announcement(text: str) -> bool:
    return bool(_MAP_HEADING.match(text.translate(dict.fromkeys(map(ord, _INVISIBLE)))))


def mask_map_promotion(text: str, links=()) -> str:
    """Replace promotion with spaces at the same offsets, for Telegram link entities."""
    positions = [i for i, char in enumerate(text) if char not in _INVISIBLE]
    visible = "".join(text[i] for i in positions)
    spans = [(positions[m.start()], positions[m.end() - 1] + 1) for m in _MAP_PROMO.finditer(visible)]
    directory = _directory_span(visible)
    if directory:
        start, stop = directory
        spans.append((positions[start], positions[stop - 1] + 1))
    for start, end, url in links:
        if re.fullmatch(_MAP_URL, url.strip(), re.IGNORECASE) and _MAP_LINK_LABEL.fullmatch(text[start:end].strip()):
            spans.append((start, end))

    chars = list(text)
    for start, end in spans:
        chars[start:end] = [char if char in "\r\n" else " " for char in chars[start:end]]
    return "".join(chars)
