"""Handle source-wide cancellation notices before geographical filtering."""

import re


_AREAS = r"(?:на|во?|по)\s+все[хм]\s+(?:ранее\s+)?(?:(?:об[ъь]?явленн|указанн|перечисленн|названн)\w*\s+)?(?:территори|регион|област|район)\w*"
_CANCEL = r"(?:об[ъь]?явлен\s+)?(?:общий\s+)?отбой(?:\s+(?:ракетной\s+)?(?:опасности|тревоги|угрозы)(?:\s+(?:по\s+|атаки\s+)?бпла)?)?"
_PLAIN = re.compile(rf"(?:{_CANCEL}\s+{_AREAS}|{_AREAS}\s+{_CANCEL})", re.I)
_SCOPE = re.compile(_AREAS, re.I)


def is_general_notice(text):
    return bool(re.search(r"\bотбой\b", text, re.I) and _SCOPE.search(text))


def linked_notices(text, source, post_id, reply_id, regions, state, now, ttl):
    """Return original posts only for an unambiguous reply from their publisher."""
    clause = re.sub(r"\s+", " ", text.strip("🟢⚪️✅! .\t\r\n")).lower()
    if not reply_id or not 0 < reply_id < post_id or not _PLAIN.fullmatch(clause):
        return []
    tagged = {"missile"} if "ракетной" in clause else set()
    if "бпла" in clause:
        tagged.add("uav")
    if len(tagged) > 1:
        return []
    targets = []
    for region in regions:
        for kind, entry in state.get(region, {}).items():
            if kind not in ("uav", "missile") or not entry or not entry.get("is_general"):
                continue
            if entry.get("source") != source or entry.get("src_msg_id") != reply_id:
                continue
            if not 0 <= now - entry["ts"] < ttl or entry.get("latest_id", reply_id) != reply_id:
                continue
            if not tagged or kind in tagged:
                targets.append((region, kind, entry["msg_id"]))
    if len({kind for _, kind, _ in targets}) != 1:
        return []
    return targets
