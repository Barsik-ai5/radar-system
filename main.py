import os
import sys
import copy
import asyncio
import requests
import time
import re
import json
import threading
from datetime import datetime, timezone
from html import escape
from pyrogram import Client, idle
from pyrogram.errors import FloodWait
from clearance import is_general_notice, linked_notices
from connection_health import TelegramHealth

from google import genai
from google.genai import types
from google.genai.errors import APIError
from dotenv import load_dotenv
from source_map import is_map_announcement, mask_map_promotion
from radar_routing import (
    has_foreign_keywords,
    has_foreign_subject_geography,
    has_region_keywords,
    is_multi_region_drone_summary,
    is_region_threat_target,
    normalize_routing_text,
    strip_foreign_from_comma_lists,
)

load_dotenv()

# === 1. ЗАЩИТА ПЕРЕМЕННЫХ ОКРУЖЕНИЯ ОТ НЕВИДИМЫХ СИМВОЛОВ (\u200b) ===
CLEAN_ENV = {
    k.replace("\u200b", "").strip(): (v.replace("\u200b", "").strip() if v else "")
    for k, v in os.environ.items()
}

def get_env(key: str, default: str = "") -> str:
    return CLEAN_ENV.get(key, default)

# === 2. ПРОФЕССИОНАЛЬНОЕ ЛОГИРОВАНИЕ ===
STATS = {"processed": 0, "sent": 0, "errors": 0}
stats_lock = threading.Lock()

def log_msg(level, tag, msg):
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"{timestamp} [{level}] [{tag}] {msg}"
    print(line, flush=True)
    if level == "ERROR":
        with stats_lock:
            STATS["errors"] += 1
        _notify_admin_async(line)

# === 3. ПРОВЕРКА КЛЮЧЕЙ И НАСТРОЙКА ИИ ===
API_ID_RAW = get_env("API_ID")
API_HASH = get_env("API_HASH")
SESSION_STRING = get_env("SESSION_STRING")

if not API_ID_RAW or not API_HASH or not SESSION_STRING:
    raise RuntimeError("[-] ОШИБКА СТАРТА: Не заданы ключи Телеграма (API_ID, API_HASH, SESSION_STRING)!")

API_ID = int(API_ID_RAW)
GEMINI_API_KEY = get_env("GEMINI_API_KEY")
if not GEMINI_API_KEY:
    raise RuntimeError("[-] ОШИБКА СТАРТА: Не задан GEMINI_API_KEY!")

HEARTBEAT_INTERVAL_SEC = int(get_env("HEARTBEAT_INTERVAL_HOURS", "6") or "6") * 3600
ALERT_TTL_SEC = 43200  # Единый срок жизни активной тревоги для реплая (12 часов)

HEALTH = TelegramHealth()
MODEL = get_env("GEMINI_MODEL") or "gemini-3.5-flash-lite"
ai_client = genai.Client(api_key=GEMINI_API_KEY)
AI_CONFIG = types.GenerateContentConfig(
    safety_settings=[
        types.SafetySetting(category="HARM_CATEGORY_HARASSMENT", threshold="BLOCK_NONE"),
        types.SafetySetting(category="HARM_CATEGORY_HATE_SPEECH", threshold="BLOCK_NONE"),
        types.SafetySetting(category="HARM_CATEGORY_SEXUALLY_EXPLICIT", threshold="BLOCK_NONE"),
        types.SafetySetting(category="HARM_CATEGORY_DANGEROUS_CONTENT", threshold="BLOCK_NONE"),
    ],
    max_output_tokens=2048,
    temperature=0.1
)

# === 4. КОНФИГУРАЦИЯ КАНАЛОВ И МАРШРУТИЗАЦИИ ===
BOTS_CONFIG = {
    "SPB": {
        "token": get_env("BOT_SPB"),
        "channel": "@RadarLO_SPB",
        "name": "Питер и Ленинградская область",
        "short_region": "Ленинградская область",
        "prompt_desc": "Санкт-Петербург и Ленинградская область -> [SPB]"
    },
    "MSK": {
        "token": get_env("BOT_MSK"),
        "channel": "@Radar_MSK_OBL",
        "name": "Москва и Московская область",
        "short_region": "Московская область",
        "prompt_desc": "Москва и Московская область -> [MSK]"
    },
    "BELGOROD": {
        "token": get_env("BOT_BELGOROD"),
        "channel": "@Radar_Belgorod_Obl",
        "name": "Белгород и Белгородская область",
        "short_region": "Белгородская область",
        "prompt_desc": "Белгород и Белгородская область -> [BELGOROD]"
    },
    "KURSK": {
        "token": get_env("BOT_KURSK"),
        "channel": "@Radar_Kursk",
        "name": "Курск и Курская область",
        "short_region": "Курская область",
        "prompt_desc": "Курск и Курская область -> [KURSK]"
    }
}

missing_bot_tokens = [reg for reg, cfg in BOTS_CONFIG.items() if not cfg.get("token")]
if missing_bot_tokens:
    raise RuntimeError(f"[-] ОШИБКА СТАРТА: Не заданы токены ботов для регионов: {', '.join(missing_bot_tokens)}!")

SOURCE_ROUTING = {
    "locatorru": ["KURSK", "BELGOROD"],
    "vrv_radar": ["SPB", "MSK"],
}

# locatorru публикует сводки по всей стране; для него нельзя подставлять регион вслепую.
MONO_REGION_SOURCES = {
}

ADMIN_CHAT_ID = get_env("ADMIN_CHAT_ID")
ADMIN_BOT_TOKEN = get_env("ADMIN_BOT_TOKEN") or next((v["token"] for v in BOTS_CONFIG.values() if v["token"]), None)

MAIN_LOOP = None
ADMIN_QUEUE = None
SOURCE_LOCKS = {}  # Поканальные блокировки для сохранения строгой хронологии постов

def _notify_admin_async(line):
    if not ADMIN_CHAT_ID or MAIN_LOOP is None:
        return
    try:
        MAIN_LOOP.call_soon_threadsafe(_enqueue_admin_line, line)
    except RuntimeError:
        pass

def _enqueue_admin_line(line):
    if ADMIN_QUEUE is None:
        return
    try:
        ADMIN_QUEUE.put_nowait(line)
    except asyncio.QueueFull:
        pass

_admin_sender = None


def sync_send_admin_message(text):
    """Retry a rejected DM via another project bot, never change the recipient."""
    global _admin_sender
    if not ADMIN_CHAT_ID or not ADMIN_BOT_TOKEN:
        return None
    private = ADMIN_CHAT_ID.isdecimal() and int(ADMIN_CHAT_ID) > 0
    tokens = [_admin_sender, ADMIN_BOT_TOKEN]
    if private:
        tokens.extend(cfg["token"] for cfg in BOTS_CONFIG.values())
    payload = {"chat_id": ADMIN_CHAT_ID, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
    for token in dict.fromkeys(filter(None, tokens)):
        sender = next((name for name, cfg in BOTS_CONFIG.items() if token == cfg["token"]), "ADMIN")
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        for attempt in range(2):
            try:
                resp = requests.post(url, json=payload, timeout=10)
                if resp.status_code == 200:
                    if token != _admin_sender:
                        log_msg("INFO", "ADMIN", f"Доставка подтверждена через {sender}")
                    _admin_sender = token
                    return True
                status = resp.status_code
                log_msg("WARN", "ADMIN", f"{sender} HTTP {status}")
                if status in (401, 403, 404) or (status == 400 and "chat not found" in resp.text.lower()):
                    break
                if status == 429 and attempt == 0:
                    delay = int(resp.json().get("parameters", {}).get("retry_after", 3)) + 1
                    if 0 < delay <= 60:
                        time.sleep(delay)
                        continue
                return None
            except Exception as exc:
                log_msg("WARN", "ADMIN", f"{sender} {type(exc).__name__}")
                return None
    return None


async def admin_notifier_worker():
    if not ADMIN_CHAT_ID:
        return
    while True:
        try:
            first_line = await ADMIN_QUEUE.get()
            ADMIN_QUEUE.task_done()
            batch = [first_line]
            deadline = time.monotonic() + 5.0
            while len(batch) < 20:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    item = await asyncio.wait_for(ADMIN_QUEUE.get(), timeout=remaining)
                    ADMIN_QUEUE.task_done()
                    batch.append(item)
                except asyncio.TimeoutError:
                    break
            raw_text = "\n\n".join(batch)
            text = f"🚨 <b>Радар: {len(batch)} ошиб(ок)</b>\n\n<pre>{escape(raw_text[:600])}</pre>"
            await asyncio.get_running_loop().run_in_executor(None, sync_send_admin_message, text)
        except asyncio.CancelledError:
            break
        except Exception as e:
            print(f"[ERROR] [ADMIN] Сбой воркера уведомлений: {e}")

async def heartbeat_worker():
    global _pending_snapshot
    if not ADMIN_CHAT_ID:
        return
    while True:
        await asyncio.sleep(HEARTBEAT_INTERVAL_SEC)
        try:
            with stats_lock:
                proc, sent, errs = STATS["processed"], STATS["sent"], STATS["errors"]
                STATS["processed"] = STATS["sent"] = STATS["errors"] = 0
            now_hb = time.time()
            expired_cleaned = False
            async with state_lock:
                active_count = 0
                for r_val in ACTIVE_ALERTS.values():
                    if not isinstance(r_val, dict):
                        continue
                    for k in ("uav", "missile"):
                        entry = r_val.get(k)
                        if isinstance(entry, dict) and isinstance(entry.get("msg_id"), int) and entry.get("msg_id", 0) > 0:
                            if now_hb - entry.get("ts", 0) < ALERT_TTL_SEC:
                                active_count += 1
                            else:
                                r_val[k] = None
                                expired_cleaned = True
                if expired_cleaned:
                    _pending_snapshot = copy.deepcopy(ACTIVE_ALERTS)
                    _state_dirty.set()
            text = (
                f"<b>Radar_AI · отчёт</b>\n{HEALTH.summary()}\n"
                f"Обработано: {proc}\nОтправлено: {sent}\n"
                f"Ошибок: {errs}\nАктивных тревог: {active_count}"
            )
            await asyncio.get_running_loop().run_in_executor(None, sync_send_admin_message, text)
        except asyncio.CancelledError:
            break
        except Exception as e:
            log_msg("ERROR", "ADMIN", f"Сбой heartbeat: {type(e).__name__}")

# === 5. ХРАНЕНИЕ СОСТОЯНИЯ ТРЕВОГ (РАЗДЕЛЬНО ДЛЯ БПЛА И РАКЕТ) ===
LEGACY_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "alerts_state.json")
STATE_FILE = "/app/data/alerts_state.json" if os.path.isdir("/app/data") else LEGACY_FILE
state_lock = None
file_write_lock = threading.Lock()

_pending_snapshot = None
_state_dirty = None

def _sanitize_slot_entry(entry):
    """Проверяет целостность структуры слота при загрузке из JSON."""
    if not isinstance(entry, dict):
        return None
    msg_id = entry.get("msg_id")
    ts = entry.get("ts", 0)
    if not isinstance(msg_id, int) or isinstance(msg_id, bool) or msg_id <= 0:
        return None
    if not isinstance(ts, (int, float)) or isinstance(ts, bool):
        ts = 0
    is_gen = bool(entry.get("is_general", False))
    src_id = entry.get("src_msg_id", 0)
    if not isinstance(src_id, int) or isinstance(src_id, bool):
        src_id = 0
    latest = entry.get("latest_id", src_id)
    return {"msg_id": msg_id, "ts": float(ts), "is_general": is_gen, "src_msg_id": src_id,
            "source": entry.get("source"), "latest_id": latest if type(latest) is int else src_id}

def _load_alerts_sync():
    path = STATE_FILE if os.path.exists(STATE_FILE) else LEGACY_FILE
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    upgraded = {}
                    for k, v in data.items():
                        if k not in BOTS_CONFIG:
                            continue
                        if isinstance(v, dict) and ("uav" in v or "missile" in v):
                            upgraded[k] = {
                                "uav": _sanitize_slot_entry(v.get("uav")),
                                "missile": _sanitize_slot_entry(v.get("missile"))
                            }
                        elif isinstance(v, dict) and isinstance(v.get("msg_id"), int) and v["msg_id"] > 0:
                            upgraded[k] = {
                                "uav": _sanitize_slot_entry({
                                    "msg_id": v["msg_id"],
                                    "ts": v.get("ts", 0),
                                    "is_general": True,
                                    "src_msg_id": 0
                                }),
                                "missile": None
                            }
                        elif isinstance(v, int) and not isinstance(v, bool) and v > 0:
                            upgraded[k] = {
                                "uav": {"msg_id": v, "ts": 0.0, "is_general": True, "src_msg_id": 0},
                                "missile": None
                            }
                        else:
                            print(f"[WARN] [STATE] Пропущена устаревшая запись состояния для {k}: {v}")
                    return upgraded
        except Exception as e:
            print(f"[WARN] [STATE] Не удалось прочитать alerts_state.json ({e}). Старт с чистого состояния.")
    return {}

def _save_alerts_sync(data) -> bool:
    with file_write_lock:
        try:
            tmp_file = STATE_FILE + ".tmp"
            with open(tmp_file, "w", encoding="utf-8") as f:
                json.dump(data, f)
            os.replace(tmp_file, STATE_FILE)
            return True
        except Exception as e:
            log_msg("ERROR", "SYSTEM", f"Ошибка записи JSON: {e}")
            return False

async def state_saver_worker():
    global _pending_snapshot
    while True:
        try:
            await _state_dirty.wait()
            _state_dirty.clear()
            snap = _pending_snapshot
            if snap is None:
                continue
            ok = await asyncio.get_running_loop().run_in_executor(None, _save_alerts_sync, snap)
            if not ok:
                await asyncio.sleep(2.0)
                _state_dirty.set()
        except asyncio.CancelledError:
            break
        except Exception as e:
            log_msg("ERROR", "SYSTEM", f"Ошибка state_saver: {e}")

PROCESSED_MESSAGES = {}
SENT_REGIONS = {}  # Порегиональная защита от дублей при частичном сбое мульти-отправки

TAG_ALIASES_LIST = {
    "SPB": ["SPB", "СПБ", "PITER", "ПИТЕР", "ПЕТЕРБУРГ", "ЛЕНИНГРАДСК"],
    "MSK": ["MSK", "МСК", "MOSCOW", "МОСКВА", "МОСКОВСК", "ПОДМОСКОВ"],
    "BELGOROD": ["BELGOROD", "БЕЛГОРОД", "БЕЛГОРОДСК"],
    "KURSK": ["KURSK", "КУРСК", "КУРСКАЯ"]
}

TAG_ALIASES = {
    k: "|".join(rf"{re.escape(a)}(?=\b|[^а-яёa-z0-9])" for a in v)
    for k, v in TAG_ALIASES_LIST.items()
}
ALL_TAGS_REGEX = "|".join(
    rf"{re.escape(tag)}(?=\b|[^а-яёa-z0-9])"
    for tags in TAG_ALIASES_LIST.values() for tag in tags
)

SIGNATURE_LINE_PATTERNS = [
    re.compile(r"^[^\w]*@\w+[^\w]*$"),
    re.compile(r"^[^\w]*(?:https?://|t\.me/)\S+[^\w]*$", re.IGNORECASE),
    re.compile(
        r"^[^\w]*(?:радар\.ру\s*\|\s*белгород|локатор\s+россии|подписаться|источник)[^\w]*(?:@\w+)?[^\w]*$",
        re.IGNORECASE
    )
]

INLINE_SIGNATURES_RE = re.compile(
    r"(?:🎯|📡|📢)?\s*(?:радар\.ру\s*\|\s*белгород|локатор\s+россии)\s*(?:[\-–—―|]\s*)?(?:@\w+)?|"
    r"@radar_ru_belgorod|@locatorru|@vrv_radar|@vrv_support|"
    r"https?://\S+|t\.me/\S+",
    re.IGNORECASE
)

IS_IGNORE_RESPONSE_RE = re.compile(
    r"^\s*\[?\s*(?:ИГНОР|IGNORE)\b|"
    r"\b(?:верни\s+только\s+слово\s+игнор|не\s+относится\s+к\s+целев|"
    r"нет\s+информации\s+о\s+целев|информации\s+недостаточно|"
    r"не\s+упоминается\s+целев|целевой\s+регион\s+отсутствует)\b",
    re.IGNORECASE
)

def is_ignore_text(text: str) -> bool:
    if not text or not text.strip():
        return True
    stripped = text.strip()
    if IS_IGNORE_RESPONSE_RE.search(stripped):
        return True
    stripped_no_punct = re.sub(r"[\W_]+", "", stripped).upper()
    return stripped_no_punct in ("ИГНОР", "IGNORE")

def clean_source_text(text: str) -> str:
    """
    Удаляет строки, состоящие только из подписей источников, и мягко вырезает
    встроенные подписи/ссылки из строк с текстом тревоги.
    """
    if not text or is_map_announcement(text):
        return ""
    text = mask_map_promotion(normalize_routing_text(text))
    if is_multi_region_drone_summary(text):
        return ""
    cleaned_lines = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            cleaned_lines.append("")
            continue
        if any(p.match(stripped) for p in SIGNATURE_LINE_PATTERNS):
            continue
        line_clean = INLINE_SIGNATURES_RE.sub("", line).strip()
        line_clean = re.sub(r"[\s\-—|🎯📡]+$", "", line_clean).strip()
        if line_clean:
            cleaned_lines.append(line_clean)
    return "\n".join(cleaned_lines).strip()

def escape_and_truncate(text: str, max_escaped_len: int = 3800) -> str:
    """
    Обрезает plain-текст строго по границе предложения или слова ДО экранирования HTML,
    гарантируя отсутствие разорванных слов и сохранность всех HTML-энтити (&amp;, &lt;, &gt;).
    """
    safe = escape(text)
    if len(safe) <= max_escaped_len:
        return safe

    limit = min(len(text), max_escaped_len)
    while limit > 100:
        cut = text[:limit]
        last_dot = max(cut.rfind(". "), cut.rfind(".\n"), cut.rfind("! "), cut.rfind("\n"))
        if last_dot > limit * 0.7:
            candidate = cut[:last_dot + 1].strip()
        else:
            last_space = cut.rfind(" ")
            candidate = (cut[:last_space].strip() + "...") if last_space > 0 else (cut.strip() + "...")

        safe_candidate = escape(candidate)
        if len(safe_candidate) <= max_escaped_len:
            return safe_candidate
        limit = min(limit - 100, int(limit * 0.92))

    return escape(text[:100].strip())[:max_escaped_len - 3] + "..."

# === 7. ПОСТ-ОБРАБОТКА, ЗАЩИТА СЁЛ И ДЕТЕРМИНИРОВАННЫЙ СВЕТОФОР ===

RED_COMBAT_RE = re.compile(
    r"\bсби(?:т[аыо]?|л[аио]?|ти[ея])\b|"
    r"\b(?:уничтожен[аыо]?|подавлен[аыо]?|перехвачен[аыо]?)\s+(?:[^\n,.!?;]{0,30}\s+)?(?:бпла|дрон\w*|беспилот\w*|фпв|fpv|цел\w*)|"
    r"работает\s+пво|работа\s+пво|тревога\s+по\s+бпла|опасность\s+атаки\s+бпла|атака\s+бпла|"
    r"фиксация\s+бпла|прол[её]т[ы]?\s+бпла|движение\s+бпла|групп[аы]\s+бпла|волна\s+бпла|"
    r"атака\s+(?:фпв|fpv)|опасность\s+по\s+(?:фпв|fpv)|"
    r"ракетная\s+опасность|авиационная\s+опасность|баллистика|обстрел|осколк|обломк",
    re.IGNORECASE
)

LIVE_URGENT_RE = re.compile(
    r"работает\s+пво|работа\s+пво|тревога\s+по\s+бпла|опасность\s+атаки\s+бпла|"
    r"фиксация\s+бпла|прол[её]т[ы]?\s+бпла|движение\s+бпла|групп[аы]\s+бпла|волна\s+бпла|"
    r"ракетная\s+опасность|авиационная\s+опасность|баллистика|опасность\s+по\s+(?:фпв|fpv)|"
    r"(?:опасност\w*|внимание|угроз\w*)\s+(?:по\s+)?(?:осколк\w*|обломк\w*)|"
    r"в\s+укрыти|не\s+подходите\s+к\s+окнам",
    re.IGNORECASE
)

DIRECTION_RE = re.compile(r"в\s+сторону|курсом\s+на|курс\s+на|в\s+направлении", re.IGNORECASE)
MILITARY_CONTEXT_RE = re.compile(
    r"бпла|дрон|фпв|fpv|беспилот|ракет|авиац|баллист|пво|цел|воздушн|снаряд|обстрел|прол[её]т|фиксац|групп|волна",
    re.IGNORECASE
)

YELLOW_TRIGGER_RE = re.compile(
    r"опасност\w*\s+(?:по\s+)?бпла|внимание\s+по\s+бпла|угроз\w*\s+(?:по\s+)?бпла",
    re.IGNORECASE
)

NEGATED_CLEAR_RE = re.compile(
    r"отбой\s+не\s+объяв|не\s+объявлял\w*\s+отбой|нет\s+отбоя|без\s+отбоя|отбоя\s+не\s+было|отбой\s+ложн",
    re.IGNORECASE
)

POSITIVE_CLEAR_RE = re.compile(
    r"\bотбой\b|(?:опасност\w*|тревог\w*|угроз\w*)\s+(?:(?:по\s+|атаки\s+)?(?:бпла|ракет\w*|авиац\w*)\s+)?(?:отменен[аыо]?|снят[аыо]?)",
    re.IGNORECASE
)

STRIP_CLEAR_CLAUSE_RE = re.compile(
    r"\bотбой\s+(?:(?:ракетной|авиационной)\s+опасности|опасности\s+(?:атаки\s+|по\s+)?(?:бпла|фпв|fpv)|"
    r"тревоги\s+по\s+бпла|опасности|тревоги|угрозы)|"
    r"(?:ракетная\s+опасность|авиационная\s+опасность|опасност\w*\s+(?:атаки\s+|по\s+)?бпла|тревог\w*\s+по\s+бпла|угроз\w*\s+(?:по\s+)?бпла)\s+"
    r"(?:отменен[аыо]?|снят[аыо]?)",
    re.IGNORECASE
)

NEGATED_THREAT_RE = re.compile(
    r"\b(?:нет|без|отсутств\w+|не\s+зафиксирован\w*|не\s+наблюда\w*)\s+"
    r"(?:(?:активн\w+|прям\w+|реальн\w+)\s+)?"
    r"(?:опасност\w*|угроз\w*|тревог\w*)(?:\s+(?:по\s+|атаки\s+|применения\s+)?(?:бпла|дрон\w*|беспилот\w*|ракет\w*))?|"
    r"(?:опасност\w*|угроз\w*|тревог\w*)\s+"
    r"(?:(?:по\s+|атаки\s+|применения\s+)?(?:бпла|дрон\w*|беспилот\w*|ракет\w*)\s+)?"
    r"(?:[^\n,.!?;]{0,20}\s+)?"
    r"(?:нет|не\s+объявлял\w*|отсутств\w+|не\s+зафиксирован\w*)",
    re.IGNORECASE
)

REFUTED_EVENT_RE = re.compile(
    r"не\s+подтвердил\w*|не\s+нашл\w*\s+подтвержден\w*|опроверг\w*|"
    r"оказал\w*\s+(?:ложн\w*|фейк\w*)|информация\s+(?:ложн\w*|не\s+соответствует)|"
    r"\bфейк\w*\b",
    re.IGNORECASE
)

ACTIVE_REGIME_RE = re.compile(
    r"\b(?:действует|сохраняется|объявлен[аыо]?|введен[аыо]?|продлен[аыо]?)\s+(?:режим\s+)?(?:опасност|тревог|угроз)|"
    r"(?:опасност\w*|тревог\w*|угроз\w*)\s+(?:(?:по\s+|атаки\s+)?(?:бпла|ракет\w*)\s+)?(?:действует|сохраняется)",
    re.IGNORECASE
)

RETROSPECTIVE_SUMMARY_RE = re.compile(
    r"за\s+ночь|прошедшей\s+ночи|в\s+течение\s+ночи|ночью\s+силами\s+пво|"
    r"дежурными\s+средствами\s+пво|за\s+сутки|за\s+прошедшие\s+сутки|"
    r"сводка\s+обстрелов|информация\s+о\s+нанесенных|"
    r"\b\d{1,2}:\d{2}\s*[–—-]\s*\d{1,2}:\d{2}\b",
    re.IGNORECASE
)

DAMAGE_SUMMARY_MARKERS_RE = re.compile(
    r"пострадал\w*|ранен\w*|поврежден\w*|разрушен\w*|обратил\w*\s+в\s+црб",
    re.IGNORECASE
)

EVENT_WORD_RE = re.compile(
    r"бпла|дрон|фпв|fpv|беспилот|опасност|тревог|отбой|сбит|сбил|пво|"
    r"ракет|авиац|атак|фиксац|прол[её]т|обстрел|взрыв|баллист|сирен|"
    r"оповещ|пострадал|поврежден|уничтож|угроз|отменен|снят",
    re.IGNORECASE
)

def post_process_region_text(reg: str, raw_region_text: str, allow_region_prepend: bool = False) -> str:
    """
    Убирает Markdown (**), мусорные префиксы (ПОСТФАКТУМ:), вычищает чужие области из списков,
    детерминированно корректирует светофор с учетом ретроспективы/отрицаний и защищает от пустых/ложных тревог.
    """
    text = normalize_routing_text(re.sub(r"(\*\*|__|~~|`)", "", raw_region_text))
    text = re.sub(r"(?m)^\s*#+\s*", "", text).strip()

    m = re.search(r"(🟢|🔴|🟡|⚪️|⚪)", text[:100])
    if not m:
        m = re.search(r"(🟢|🔴|🟡|⚪️|⚪)", text)

    had_explicit_light = bool(m)
    original_light = m.group(1) if m else "🟡"
    if original_light == "⚪️":
        original_light = "⚪"

    if m:
        body = (text[:m.start()] + " " + text[m.end():]).strip()
    else:
        body = text.strip()

    body = re.sub(
        r"^(?:ПОСТФАКТУМ|ИНФО\s*\(ПОСТФАКТУМ\)|ИНФО|СВОДКА|ПРЕДУПРЕЖДЕНИЕ|ПРЯМАЯ УГРОЗА)\s*[:—\-]\s*",
        "",
        body,
        flags=re.IGNORECASE
    ).strip()
    body = re.sub(r"^ОТБОЙ\s*[:—\-]\s*", "Отбой ", body, flags=re.IGNORECASE).strip()

    if is_map_announcement(body):
        return ""
    body = mask_map_promotion(body).rstrip(" \t\r\n-–—|🗺️🔗")
    body = strip_foreign_from_comma_lists(body, reg)
    if not body or len(body.strip(" —-:,.!?")) < 3:
        return ""

    body_low = body.lower()

    has_event_word = bool(EVENT_WORD_RE.search(body_low))
    if not had_explicit_light and not has_event_word:
        return ""

    is_siren_check = "проверка систем оповещения" in body_low or "плановая проверка" in body_low
    has_refutation = bool(REFUTED_EVENT_RE.search(body_low))
    has_negated_clear = bool(NEGATED_CLEAR_RE.search(body_low))
    has_positive_clear = bool(POSITIVE_CLEAR_RE.search(body_low)) and not has_negated_clear and not has_refutation
    has_negated_threat = bool(NEGATED_THREAT_RE.search(body_low))
    is_active_regime = bool(ACTIVE_REGIME_RE.search(body_low)) and not has_negated_threat and not has_refutation

    body_without_clear = STRIP_CLEAR_CLAUSE_RE.sub(" ", body_low) if has_positive_clear else body_low
    has_live_urgent = bool(LIVE_URGENT_RE.search(body_without_clear)) and not has_refutation
    has_red_combat = bool(RED_COMBAT_RE.search(body_without_clear)) and not has_refutation
    has_red_direction = (
        bool(DIRECTION_RE.search(body_without_clear))
        and bool(MILITARY_CONTEXT_RE.search(body_without_clear))
        and not has_refutation
    )
    has_red = has_red_combat or has_red_direction

    has_yellow = (
        bool(YELLOW_TRIGGER_RE.search(body_without_clear))
        and not has_negated_threat
        and not has_refutation
    )

    is_retrospective = (
        (
            bool(RETROSPECTIVE_SUMMARY_RE.search(body_low))
            or (original_light == "⚪" and (bool(DAMAGE_SUMMARY_MARKERS_RE.search(body_low)) or len(body) > 180))
        )
        and not is_active_regime
        and not has_live_urgent
        and not has_positive_clear
    )

    if has_negated_clear and original_light == "🟢":
        original_light = "🟡"

    is_all_clear = (
        (
            has_positive_clear
            and not has_red
            and not has_live_urgent
            and not has_yellow
            and not has_negated_clear
            and not has_negated_threat
            and not is_active_regime
            and not is_retrospective
            and not has_refutation
        )
        or (
            original_light == "🟢"
            and not has_negated_clear
            and not has_negated_threat
            and not has_red
            and not has_live_urgent
            and not has_yellow
            and not is_active_regime
            and not is_retrospective
            and not has_refutation
        )
    )

    if is_siren_check or has_refutation:
        light = "⚪"
    elif is_retrospective:
        light = "⚪"
    elif has_red or has_live_urgent:
        light = "🔴"
    elif is_all_clear:
        light = "🟢"
    elif has_negated_clear:
        light = "🟡"
    elif has_negated_threat:
        light = "⚪"
    elif has_yellow or is_active_regime:
        light = "🟡"
    elif original_light == "🟢":
        light = "⚪"
    else:
        light = original_light

    short_region_name = BOTS_CONFIG[reg]["short_region"]
    if not has_event_word and had_explicit_light and len(body) < 60 and has_region_keywords(body, reg):
        if light == "🟢":
            body = f"{body} — отбой опасности по БПЛА."
        elif light == "🟡":
            body = f"{body} — опасность по БПЛА."
        elif light == "🔴":
            body = f"{body} — тревога по БПЛА."

    # Подставляем название области ТОЛЬКО для разрешенных моно-каналов и при полном отсутствии чужих регионов
    if allow_region_prepend and not has_region_keywords(body, reg) and not has_foreign_keywords(body, reg):
        body = f"{short_region_name} — {body}"

    return f"{light} {body}"

class AsyncRateLimiter:
    def __init__(self, rate, per):
        self.rate = rate
        self.per = per
        self.allowance = min(rate, 3)
        self.last_check = time.monotonic()
        self.lock = None

    async def acquire(self):
        if self.lock is None:
            self.lock = asyncio.Lock()
        async with self.lock:
            current = time.monotonic()
            time_passed = current - self.last_check
            self.allowance += time_passed * (self.rate / self.per)
            if self.allowance > self.rate:
                self.allowance = self.rate
            if self.allowance < 1.0:
                await asyncio.sleep((1.0 - self.allowance) * (self.per / self.rate))
                self.last_check = time.monotonic()
                self.allowance = 0.0
            else:
                self.last_check = current
                self.allowance -= 1.0

ai_rate_limiter = AsyncRateLimiter(15, 60)
ai_semaphore = asyncio.Semaphore(3)
app = Client("radar_bot", in_memory=True, session_string=SESSION_STRING, api_id=API_ID, api_hash=API_HASH)

def sync_send_to_channel(region, text, reply_to=None, require_reply=False):
    bot_info = BOTS_CONFIG.get(region)
    if not bot_info or not bot_info.get("token"):
        log_msg("ERROR", "CONFIG", f"Не задан токен для региона {region}")
        return None
    url = f"https://api.telegram.org/bot{bot_info['token']}/sendMessage"
    channel_link = f"https://t.me/{bot_info['channel'].replace('@', '')}"
    safe_name = escape(bot_info["name"])
    safe_body = escape_and_truncate(text)
    final_text = (
        f"{safe_body}\n\n📡 Дозор.ру | {safe_name} - <a href='{channel_link}'>Подписаться</a>"
        "\n🌐 VPN и обход бс - "
        "<a href='https://t.me/wisekeys_bot?start=partner_liFrxZ0009j4PVmpm9F1hWK08qI'>тык</a>"
    )
    payload = {
        "chat_id": bot_info["channel"],
        "text": final_text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True
    }
    if reply_to and isinstance(reply_to, int) and reply_to > 0:
        payload["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": not require_reply}

    for attempt in range(3):
        try:
            response = requests.post(url, json=payload, timeout=15)
            if response.status_code == 200:
                return response.json().get("result", {}).get("message_id")
            elif response.status_code == 429:
                retry_sec = int(response.json().get("parameters", {}).get("retry_after", 3)) + 1
                log_msg("WARN", "TG", f"[{region}] Лимит Telegram 429, ожидание {retry_sec} сек.")
                time.sleep(min(retry_sec, 120))
                continue
            elif response.status_code in [400, 401, 403, 404]:
                log_msg("ERROR", "TG", f"[{region}] Ошибка Telegram ({response.status_code}): {response.text[:200]}")
                return None
            else:
                time.sleep(2)
        except requests.exceptions.ReadTimeout:
            log_msg("WARN", "TG", f"[{region}] ReadTimeout при отправке (статус неизвестен, без повтора во избежание дубля).")
            return -1
        except Exception as e:
            log_msg("WARN", "TG", f"[{region}] Сетевая ошибка (попытка {attempt+1}): {type(e).__name__}")
            time.sleep(2)

    log_msg("ERROR", "TG", f"[{region}] Не удалось отправить сообщение после 3 попыток.")
    return None

async def process_with_ai(text, source, allowed_regions):
    regions_desc = "\n   ".join(BOTS_CONFIG[r]["prompt_desc"] for r in allowed_regions)
    allowed_tags_str = ", ".join(f"[{r}]" for r in allowed_regions)

    prompt = f"""
Ты — строгий военный радар-диспетчер. Твоя задача — проанализировать сообщение и подготовить точный пост для Telegram-канала.
Источник: {source}
Текст:
{text}

ПРАВИЛА (ВЫПОЛНЯТЬ СТРОГО):

1. ЦЕЛЕВЫЕ РЕГИОНЫ ДАННОГО ИСТОЧНИКА:
   {regions_desc}
   - Если в тексте НЕТ информации, относящейся к указанным выше целевым регионам (например, речь идет только про Краснодарский край, Анапу, Сочи, Крым, Воронеж, Ростов, Брянск, Орел, Пермь, Ульяновск, Самару, Пензу, Удмуртию или время "10:00 мск") — верни ТОЛЬКО одно слово: ИГНОР
   - Строго различай ЦЕЛЬ опасности и точку вылета: регион перед тире (или в списке, где объявлены опасность/отбой/работа ПВО) — целевой; упоминания после «от», «из», «со стороны», «покинул», «ушёл из», «вылетел из» — точка вылета, а НЕ цель.
   - Топоним целевого региона только в конструкции «от <района/области>» или «из <района/области>» не даёт права отправлять пост этому региону. Например, «Орловская область — опасность по БПЛА от Поныри, Курская область» для KURSK и BELGOROD означает ИГНОР.
   - Направление на целевой регион считается угрозой только при явном векторе («в сторону», «в направлении», «курс/курсом на», «далее на», «прошёл БПЛА на», «подлёт к»). Сохраняй исходный регион в тексте направления, если он нужен для смысла.
   - Никогда не подменяй чужую область в начале сообщения названием целевого региона. Не добавляй [KURSK] или [BELGOROD], если соответствующая область/город не является целью или явным адресатом вектора движения.
   - Если в посте перечислено несколько областей (например, "Курская область, Орловская область — отбой опасности по БПЛА"), УДАЛИ все чужие области и оставь ТОЛЬКО наш целевой регион!
   - Если список населённых пунктов перед чужой областью относится к этой чужой области, удали весь сегмент целиком; не оставляй эти населённые пункты без их области.
   - Соседний регион разрешено оставить ТОЛЬКО если он указывает направление пролёта в наш регион или из него (например: "Курская область — пролёт БПЛА в сторону Орла").
   - Внутри нашего целевого региона сохраняй ВСЕ названия городов, районов, округов и сёл на 100%!

2. ПОЛНОТА, ГРАМОТНОСТЬ И ЧИСТОТА ТЕКСТА:
   - КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО использовать Markdown-разметку: никаких звездочек **, нижних подчеркиваний __ или решеток #. Пиши чистым текстом!
   - Запрещено писать слова "ПОСТФАКТУМ:", "ИНФО:", "СВОДКА:" перед текстом.
   - Каждый пост обязан содержать И географию (область/район/город), И полную суть события. Запрещено выдавать огрызки из 2 слов вроде "Курская область" или "Уничтожено БПЛА: Курская область" без количества сбитых целей!
   - В сводках обстрелов и последствий по районам пиши грамотным русским языком, сохраняй все районы, села и факты полностью, НЕ обрывай текст и НЕ придумывай странных склеенных слов (пиши "от удара дрона сгорел автомобиль", а не "сгорел дрон-автомобиль").

3. СВЕТОФОРЫ (выбери ровно один эмодзи в самом начале после тега):
   🔴 — Прямая угроза ПРЯМО СЕЙЧАС: сбитие БПЛА, сбили БПЛА, работа ПВО, тревога по БПЛА, фиксация БПЛА, пролёт/движение/курс БПЛА, атака БПЛА или FPV, опасность по FPV, опасность по осколкам/обломкам, ракетная/авиационная опасность, баллистика, обстрел. (Одиночное "Сбитие БПЛА" или "Работа ПВО" — это СТРОГО 🔴!).
   🟡 — Предупреждение: общее объявление режима "Опасность по БПЛА", "Внимание по БПЛА" (когда объявлена опасность по области/району, но без конкретных пролётов, работы ПВО и сбитий).
   🟢 — Отбой: отбой любой опасности или тревоги. Если сообщение содержит "Текущее обновление", определяй отбой ТОЛЬКО по "Текущему обновлению".
   ⚪ — Итоговая сводка за прошедший период: только большие отчёты за ночь/сутки ("Ночью силами ПВО уничтожено...", сводки о пострадавших и разрушениях на земле за день).

4. МУСОР = ИГНОР:
   - Реклама, сборы денег, казино, проверка сирен в других регионах — верни ТОЛЬКО слово: ИГНОР

ФОРМАТ ОТВЕТА СТРОГО ТАКОЙ:
[ТЕГ_РЕГИОНА] 🔴/🟡/🟢/⚪ Текст сообщения

КАЖДЫЙ БЛОК РЕГИОНА НАЧИНАЙ С НОВОЙ СТРОКИ.
ИСПОЛЬЗУЙ ТОЛЬКО РАЗРЕШЕННЫЕ АНГЛИЙСКИЕ ТЕГИ: {allowed_tags_str}.
"""
    for attempt in range(3):
        try:
            response = await asyncio.wait_for(
                ai_client.aio.models.generate_content(
                    model=MODEL, contents=prompt, config=AI_CONFIG
                ),
                timeout=50.0
            )
            if response.text and response.text.strip():
                return response.text.strip()
            reason = "пустой ответ"
            delay = 2
        except asyncio.TimeoutError:
            reason, delay = "таймаут", 2
        except APIError as exc:
            code = getattr(exc, "code", None)
            reason = f"{type(exc).__name__} HTTP {code}"
            if "safety" in str(exc).lower():
                log_msg("WARN", "AI", "Ответ отклонён фильтром Gemini")
                return "ИГНОР"
            if code in (400, 401, 403, 404):
                log_msg("ERROR", "AI", f"{MODEL} {reason}. Проверьте модель и доступ.")
                return None
            delay = 30 if code == 429 else 3
        except Exception as exc:
            reason, delay = type(exc).__name__, 3
        log_msg("WARN", "AI", f"{MODEL} {attempt + 1}/3 — {reason}")
        if attempt < 2:
            await asyncio.sleep(delay)
    return None


async def request_review(source, msg_id, regions):
    labels = ", ".join(regions) or "регион не указан"
    log_msg("WARN", "REVIEW", f"Отбой требует проверки ({source}/{msg_id}, {labels})")
    if ADMIN_CHAT_ID:
        text = (f"⚠️ Проверь отбой вручную · {labels}\n"
                f"<a href='https://t.me/{source}/{msg_id}'>Открыть сообщение источника</a>\n"
                "Автоматическая публикация приостановлена для этого сообщения. "
                "Если отбой подтверждается, опубликуй его ответом на предупреждение.")
        if not await asyncio.to_thread(sync_send_admin_message, text):
            log_msg("ERROR", "REVIEW", "Не удалось доставить запрос на проверку.")


async def handle_general(message, source, regions, text, key):
    global _pending_snapshot
    reply_id = getattr(message, "reply_to_message_id", None) or getattr(message.reply_to_message, "id", None)
    async with state_lock:
        targets = linked_notices(text, source, message.id, reply_id, regions, ACTIVE_ALERTS,
                                 time.time(), ALERT_TTL_SEC)
        active = [r for r in regions if any(e and 0 <= time.time() - e["ts"] < ALERT_TTL_SEC
                                           for e in ACTIVE_ALERTS.get(r, {}).values())]
    if not targets:
        await request_review(source, message.id, active)
        return
    for reg, kind, anchor in targets:
        sent_key = f"{key}_{reg}"
        if sent_key in SENT_REGIONS:
            continue
        # The reply supplies the scope. Do not invent a region or category in the text.
        body = "🟢 " + text.lstrip("⚪️🟢✅ ").strip()
        sent = await asyncio.to_thread(sync_send_to_channel, reg, body, anchor, True)
        if not sent or sent < 0:
            log_msg("ERROR", "REVIEW", f"[{reg}] Доставка отбоя не подтверждена. Проверь канал.")
            continue
        SENT_REGIONS[sent_key] = time.time()
        with stats_lock:
            STATS["sent"] += 1
        log_msg("INFO", "SEND", f"[{reg}] Отбой опубликован ответом на {anchor}")
        async with state_lock:
            entry = ACTIVE_ALERTS[reg].get(kind)
            if entry and entry["msg_id"] == anchor:
                ACTIVE_ALERTS[reg][kind] = None
                _pending_snapshot = copy.deepcopy(ACTIVE_ALERTS)
                _state_dirty.set()


@app.on_message()
async def radar_handler(client, message):
    global _pending_snapshot
    if not message.chat:
        return
    username = (message.chat.username or "").lower()
    if username not in SOURCE_ROUTING:
        return

    if HEALTH.last_post is None:
        log_msg("INFO", "HEALTH", "Получено первое сообщение источника")
    HEALTH.last_post = time.monotonic()
    now_ts = time.time()
    source_msg_key = f"{message.chat.id}_{message.id}"
    if source_msg_key in PROCESSED_MESSAGES:
        return
    PROCESSED_MESSAGES[source_msg_key] = now_ts

    with stats_lock:
        STATS["processed"] += 1
    if len(PROCESSED_MESSAGES) > 500:
        cutoff = now_ts - 3600
        old_keys = [k for k, ts_val in PROCESSED_MESSAGES.items() if ts_val < cutoff]
        for k in (old_keys or list(PROCESSED_MESSAGES.keys())[:100]):
            PROCESSED_MESSAGES.pop(k, None)
    if len(SENT_REGIONS) > 1000:
        cutoff = now_ts - 7200
        old_r_keys = [k for k, ts_val in SENT_REGIONS.items() if ts_val < cutoff]
        for k in (old_r_keys or list(SENT_REGIONS.keys())[:200]):
            SENT_REGIONS.pop(k, None)

    raw_text = message.text or message.caption or ""
    if not raw_text:
        return

    clean_current = clean_source_text(raw_text)
    if not clean_current:
        return

    if message.reply_to_message:
        reply_raw = message.reply_to_message.text or message.reply_to_message.caption or ""
        clean_reply = clean_source_text(reply_raw)
        if clean_reply:
            text = f"Исходное сообщение: {clean_reply}\n\nТекущее обновление: {clean_current}"
        else:
            text = clean_current
    else:
        text = clean_current

    if message.date:
        d = message.date
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        if now_ts - d.timestamp() > 7200 or now_ts - d.timestamp() < -300:
            return

    allowed_regions = SOURCE_ROUTING[username]
    if is_general_notice(clean_current):
        async with SOURCE_LOCKS[username]:
            await handle_general(message, username, allowed_regions, clean_current, source_msg_key)
        return
    matched_regions = [reg for reg in allowed_regions if is_region_threat_target(text, reg)]
    is_mono_source = (username in MONO_REGION_SOURCES)

    # Подстановка допустима только для явно настроенного моно-регионального источника.
    if not matched_regions and is_mono_source:
        single_reg = MONO_REGION_SOURCES[username]
        text_low = text.lower()
        has_alert_word = any(w in text_low for w in ["бпла", "опасност", "тревог", "отбой", "ракет", "пво", "сбит", "сбил", "обстрел"])
        if has_alert_word and not has_foreign_keywords(text, single_reg):
            matched_regions = [single_reg]
            text = f"({BOTS_CONFIG[single_reg]['short_region']}) {text}"

    if not matched_regions:
        return

    if username not in SOURCE_LOCKS:
        SOURCE_LOCKS[username] = asyncio.Lock()
    source_lock = SOURCE_LOCKS[username]

    async with source_lock:
        await ai_rate_limiter.acquire()
        async with ai_semaphore:
            result = await process_with_ai(text, username, matched_regions)

        if result is None:
            PROCESSED_MESSAGES.pop(source_msg_key, None)
            log_msg("ERROR", "AI", f"[{username}] Gemini не вернул результат (MSG_ID: {message.id})")
            return

        if is_ignore_text(result):
            return

        log_msg("INFO", "AI", f"Ответ ИИ:\n{result[:300]}")

        result = re.sub(
            rf"(?<!^)(?<!\n)\s*(\[(?:{ALL_TAGS_REGEX})[^\]]*\]\s*[🔴🟢🟡⚪])",
            r"\n\1",
            result,
            flags=re.IGNORECASE
        )

        state_changed = False
        current_ts = time.time()
        found_any_tags = False
        parsed_regions = []
        any_send_failed = False

        for reg in matched_regions:
            reg_send_key = f"{source_msg_key}_{reg}"
            if reg_send_key in SENT_REGIONS:
                found_any_tags = True
                parsed_regions.append(reg)
                continue

            reg_aliases = TAG_ALIASES[reg]
            pattern = rf"(?:^|\n)\s*\[(?:{reg_aliases})[^\]]*\]\s*(.*?)(?=\n\s*\[(?:{ALL_TAGS_REGEX})[^\]]*\]\s*[🔴🟢🟡⚪]|\Z)"

            matches = list(re.finditer(pattern, result, re.IGNORECASE | re.DOTALL))
            if matches:
                region_text = matches[-1].group(1).strip()
            elif (
                len(matched_regions) == 1
                and not re.search(rf"\[(?:{ALL_TAGS_REGEX})[^\]]*\]", result, re.IGNORECASE)
                and bool(re.match(r"^\s*(?:🟢|🔴|🟡|⚪️|⚪)", result))
            ):
                region_text = result.strip()
            else:
                continue

            region_text = re.sub(r"\s*\[[^\]]*$", "", region_text).strip()
            if is_ignore_text(region_text):
                continue

            region_text = post_process_region_text(reg, region_text, allow_region_prepend=is_mono_source)
            if not region_text:
                continue

            if not is_region_threat_target(text, reg):
                log_msg("WARN", "FILTER", f"[{reg}] Отклонен: в исходном сообщении нет подтвержденной цели: {region_text[:100]}")
                continue

            if (
                not is_region_threat_target(region_text, reg)
                or has_foreign_subject_geography(region_text, reg)
            ):
                log_msg("WARN", "FILTER", f"[{reg}] Отклонен финальным валидатором географии: {region_text[:100]}")
                continue

            found_any_tags = True
            parsed_regions.append(reg)

            head = region_text.lstrip()[:20]
            is_green = "🟢" in head
            is_red = "🔴" in head
            is_yellow = "🟡" in head

            text_low = region_text.lower()
            is_missile_type = any(w in text_low for w in ["ракет", "авиац", "баллист"])
            is_uav_type = any(w in text_low for w in ["бпла", "дрон", "беспилот", "фпв", "fpv"])
            if is_green:
                source_low = clean_current.lower()
                original_missile = any(w in source_low for w in ("ракет", "авиац", "баллист"))
                original_uav = any(w in source_low for w in ("бпла", "дрон", "беспилот", "фпв", "fpv"))
                if (is_missile_type == is_uav_type
                        or (original_missile, original_uav) != (is_missile_type, is_uav_type)
                        or not POSITIVE_CLEAR_RE.search(clean_current)
                        or NEGATED_CLEAR_RE.search(clean_current)):
                    await request_review(username, message.id, [reg])
                    continue
            alert_slot = "missile" if is_missile_type else "uav"

            is_general_alert = is_yellow or (
                is_red and any(w in text_low for w in [
                    "ракетная опасность", "авиационная опасность", "тревога по бпла", "опасность атаки бпла"
                ])
                and not bool(re.search(r"\bсби(?:т[аыо]?|л[аио]?|ти[ея])\b|фиксация|прол[её]т", text_low))
            )

            reply_to = None
            snapshot_slot_ids = {}
            async with state_lock:
                reg_state = ACTIVE_ALERTS.get(reg) or {"uav": None, "missile": None}
                for s_key in ("uav", "missile"):
                    s_val = reg_state.get(s_key)
                    snapshot_slot_ids[s_key] = s_val.get("msg_id") if isinstance(s_val, dict) else None

                if is_green:
                    entry = reg_state.get(alert_slot)
                    if entry and 0 <= current_ts - entry["ts"] < ALERT_TTL_SEC:
                        if entry.get("latest_id", entry["src_msg_id"]) >= message.id:
                            log_msg("WARN", "REVIEW", f"[{reg}] Устаревший отбой пропущен")
                            continue
                        reply_to = entry["msg_id"]

            loop = asyncio.get_running_loop()
            msg_id = await loop.run_in_executor(None, sync_send_to_channel, reg, region_text, reply_to)

            if msg_id is None:
                any_send_failed = True
            elif msg_id == -1:
                SENT_REGIONS[reg_send_key] = current_ts
            elif isinstance(msg_id, int) and msg_id > 0:
                SENT_REGIONS[reg_send_key] = current_ts
                log_msg("INFO", "SEND", f"[{reg}] Успешно (MSG_ID: {msg_id}, REPLY_TO: {reply_to})")
                with stats_lock:
                    STATS["sent"] += 1

                async with state_lock:
                    reg_state = ACTIVE_ALERTS.setdefault(reg, {"uav": None, "missile": None})
                    if is_green:
                        cur_slot = reg_state.get(alert_slot)
                        if cur_slot and cur_slot["msg_id"] == snapshot_slot_ids[alert_slot]:
                            reg_state[alert_slot] = None
                            state_changed = True
                    elif is_red or is_yellow:
                        slots_to_set = ("missile", "uav") if (is_missile_type and is_uav_type) else (alert_slot,)
                        for s_key in slots_to_set:
                            active_entry = reg_state.get(s_key)
                            is_expired = (not active_entry) or (current_ts - active_entry.get("ts", 0) > ALERT_TTL_SEC)
                            has_valid_id = isinstance(active_entry, dict) and isinstance(active_entry.get("msg_id"), int) and active_entry["msg_id"] > 0
                            latest = (active_entry or {}).get("latest_id", (active_entry or {}).get("src_msg_id", 0))
                            if latest >= message.id:
                                continue
                            if is_expired or not has_valid_id or (is_general_alert and not active_entry.get("is_general")):
                                reg_state[s_key] = {
                                    "msg_id": msg_id, "ts": current_ts, "is_general": is_general_alert,
                                    "src_msg_id": message.id, "source": username, "latest_id": message.id
                                }
                            else:
                                active_entry["latest_id"] = message.id
                            state_changed = True

        if any_send_failed:
            PROCESSED_MESSAGES.pop(source_msg_key, None)

        # Телеметрия пропущенных регионов
        if state_changed or found_any_tags:
            all_legit_tags = []
            for m in re.finditer(rf"\[(?:{ALL_TAGS_REGEX})[^\]]*\]", result, re.IGNORECASE):
                pos = m.start()
                at_line_start = (pos == 0 or result[pos - 1] == "\n")
                after = result[m.end():m.end() + 5]
                has_light_after = bool(re.match(r"\s*[🔴🟢🟡⚪]", after))
                if at_line_start or has_light_after:
                    all_legit_tags.append(m.group(0))

            found_regions = set()
            for tag in all_legit_tags:
                tag_upper = tag.upper()
                for reg in matched_regions:
                    aliases = TAG_ALIASES_LIST.get(reg, [])
                    if any(alias.upper() in tag_upper for alias in aliases):
                        found_regions.add(reg)
                        break

            missed_regions = found_regions - set(parsed_regions)
            if missed_regions:
                log_msg("WARN", "PARSE", f"Пропущены регионы {missed_regions}. Теги: {all_legit_tags}")
                log_msg("WARN", "AI_FULL", f"Full response:\n{result[:1000]}")

        if not found_any_tags:
            log_msg("WARN", "PARSE", "Пост не прошел финальную проверку или без валидных тегов.")
            log_msg("WARN", "AI_FULL", f"Full response:\n{result[:1000]}")

        if state_changed:
            async with state_lock:
                _pending_snapshot = copy.deepcopy(ACTIVE_ALERTS)
            _state_dirty.set()

def check_publishers():
    """Verify bot identity and publish permission without sending test posts."""
    for region, config in BOTS_CONFIG.items():
        base = f"https://api.telegram.org/bot{config['token']}"
        try:
            identity = requests.get(f"{base}/getMe", timeout=8)
            if identity.status_code != 200:
                log_msg("WARN", "BOT", f"{region} getMe HTTP {identity.status_code}")
                continue
            user = identity.json()["result"]
            response = requests.get(f"{base}/getChatMember",
                                    params={"chat_id": config["channel"], "user_id": user["id"]}, timeout=8)
            member = response.json().get("result") or {}
            can_post = member.get("status") == "creator" or member.get("can_post_messages") is True
            log_msg("INFO" if can_post else "WARN", "BOT",
                    f"{region} @{user['username']} can_post={can_post} HTTP {response.status_code}")
        except Exception as exc:
            log_msg("WARN", "BOT", f"{region} {type(exc).__name__}")


async def check_model():
    # Metadata only. No user messages or generated posts.
    try:
        await asyncio.wait_for(ai_client.aio.models.get(model=MODEL), 20)
        log_msg("INFO", "MODEL", f"{MODEL} metadata OK")
    except Exception as exc:
        code = getattr(exc, "code", None)
        log_msg("ERROR" if code in (401, 403, 404) else "WARN", "MODEL",
                f"{MODEL} metadata {type(exc).__name__} code={code}")


async def recover_connection(delay=5):
    # Replace the process rather than leaving a second Pyrogram consumer running.
    log_msg("WARN", "HEALTH", f"Перезапуск клиента через {delay} с")
    if ADMIN_CHAT_ID and not os.getenv("RADAR_RECOVERING"):
        try:
            await asyncio.wait_for(asyncio.to_thread(
                sync_send_admin_message, "⚠️ Radar_AI потерял связь с Telegram. Переподключаюсь."
            ), 12)
        except asyncio.TimeoutError:
            pass
    await asyncio.sleep(delay)
    if _pending_snapshot is not None:
        await asyncio.to_thread(_save_alerts_sync, copy.deepcopy(ACTIVE_ALERTS))
    os.environ["RADAR_RECOVERING"] = "1"
    sys.stdout.flush()
    os.execv(sys.executable, [sys.executable, *sys.argv])


async def warm_up():
    await app.start()
    async for _ in app.get_dialogs(limit=50):
        pass


async def main():
    global MAIN_LOOP, ADMIN_QUEUE, ACTIVE_ALERTS, state_lock, _state_dirty, SOURCE_LOCKS
    state_lock = asyncio.Lock()
    _state_dirty = asyncio.Event()
    SOURCE_LOCKS = {src: asyncio.Lock() for src in SOURCE_ROUTING}
    MAIN_LOOP = asyncio.get_running_loop()
    ADMIN_QUEUE = asyncio.Queue(maxsize=200)
    ACTIVE_ALERTS = await MAIN_LOOP.run_in_executor(None, _load_alerts_sync)
    log_msg("INFO", "START", "Radar_AI v19 connecting to Telegram")
    try:
        await asyncio.wait_for(warm_up(), timeout=100)
    except FloodWait as exc:
        await recover_connection(max(60, int(exc.value) + 1))
        return
    except (OSError, asyncio.TimeoutError) as exc:
        log_msg("WARN", "START", type(exc).__name__)
        await recover_connection(60)
        return
    recovered = os.environ.pop("RADAR_RECOVERING", None)
    log_msg("INFO", "READY", f"Radar_AI v19 Telegram connected, admin={bool(ADMIN_CHAT_ID)}, persistent={STATE_FILE != LEGACY_FILE}")
    notifier_task = asyncio.create_task(admin_notifier_worker())
    heartbeat_task = asyncio.create_task(heartbeat_worker())
    state_saver_task = asyncio.create_task(state_saver_worker())
    monitor = asyncio.create_task(HEALTH.monitor(app, log_msg, _notify_admin_async, recover_connection))
    model_check = asyncio.create_task(check_model())
    publisher_check = asyncio.create_task(asyncio.to_thread(check_publishers))
    try:
        if ADMIN_CHAT_ID:
            status = "переподключён" if recovered else "запущен"
            sent = await asyncio.to_thread(sync_send_admin_message, f"✅ <b>Radar_AI v19 {status}</b>")
            if not sent:
                log_msg("WARN", "ADMIN", "Уведомление о запуске не доставлено")
        await idle()
    finally:
        monitor.cancel()
        model_check.cancel()
        publisher_check.cancel()
        await asyncio.gather(monitor, model_check, publisher_check, return_exceptions=True)
        if state_saver_task and not state_saver_task.done():
            state_saver_task.cancel()
            try:
                await asyncio.wait_for(state_saver_task, timeout=5.0)
            except (asyncio.CancelledError, Exception):
                pass
        if _pending_snapshot is not None:
            _save_alerts_sync(_pending_snapshot)
        tasks = [t for t in (notifier_task, heartbeat_task) if t and not t.done()]
        for t in tasks:
            t.cancel()
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=10.0)
            for t in pending:
                t.cancel()
        await app.stop()

if __name__ == "__main__":
    app.run(main())
