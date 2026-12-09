"""
Telegram Username Monitor & Generator Bot
(бесплатный бот для отслеживания и генерации свободных никнеймов).

Зависимости:
    pip install aiogram>=3.10 aiohttp beautifulsoup4

Локальный запуск:
    export BOT_TOKEN="123456:ABC-DEF..."
    python username_monitor_bot.py

Запуск на Render (Free Web Service):
    Бот автоматически поднимает HTTP-сервер на порту $PORT (если переменная задана),
    чтобы проходить health-check Render (/ и /healthz -> 200 OK).

Возможности:
- Проверка доступности ника (t.me + Fragment).
- Фоновый мониторинг списка ников с уведомлением при освобождении.
- Генерация свободных никнеймов: случайных (благозвучных или произвольных)
  и тематических (/gen <тема>), с фильтрами по длине, цифрам и подчёркиванию.
"""

import asyncio
import logging
import os
import random
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Optional

import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from bs4 import BeautifulSoup

# ---------------------------------------------------------------------------
# Конфигурация
# ---------------------------------------------------------------------------
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
DB_PATH = os.getenv("DB_PATH", "watchlist.db")
PORT = os.getenv("PORT", "").strip()
DEFAULT_INTERVAL_MINUTES = 5
MIN_INTERVAL_MINUTES = 1
REQUEST_TIMEOUT_SEC = 15
DELAY_BETWEEN_CHECKS_SEC = 1.5

GEN_TARGET_FREE_COUNT = 5
GEN_MAX_ATTEMPTS = 18
GEN_CHECK_DELAY_SEC = 0.35

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}

USERNAME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_]{4,31}$")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("username_monitor_bot")


# ---------------------------------------------------------------------------
# Модели и проверка статуса
# ---------------------------------------------------------------------------
class UsernameStatus(str, Enum):
    LIKELY_FREE = "likely_free"
    TAKEN = "taken"
    FRAGMENT_AUCTION = "fragment_auction"
    FRAGMENT_FOR_SALE = "fragment_for_sale"
    FRAGMENT_AVAILABLE = "fragment_available"
    INVALID = "invalid"
    ERROR = "error"


@dataclass
class CheckResult:
    username: str
    status: UsernameStatus
    details: str
    checked_at: str

    @property
    def badge(self) -> str:
        mapping = {
            UsernameStatus.LIKELY_FREE: "🟢 Вероятно свободен",
            UsernameStatus.TAKEN: "🔴 Занят",
            UsernameStatus.FRAGMENT_AUCTION: "🟡 На аукционе Fragment",
            UsernameStatus.FRAGMENT_FOR_SALE: "🟡 Продаётся на Fragment",
            UsernameStatus.FRAGMENT_AVAILABLE: "🟢 Доступен на Fragment",
            UsernameStatus.INVALID: "⚪ Некорректный формат",
            UsernameStatus.ERROR: "⚠️ Ошибка проверки",
        }
        return mapping.get(self.status, "❓ Неизвестно")


@dataclass
class GenFilter:
    min_len: int = 5
    max_len: int = 10
    allow_digits: bool = False
    allow_underscore: bool = False
    pronounceable: bool = True
    last_topic: str = ""


def normalize_username(raw: str) -> str:
    return raw.strip().lstrip("@").lower()


def validate_username(username: str) -> Optional[str]:
    if not username:
        return "Пустой никнейм."
    if len(username) < 5:
        return "В Telegram бесплатные ники должны быть длиной от 5 символов (короткие доступны только на Fragment)."
    if len(username) > 32:
        return "Максимальная длина ника в Telegram — 32 символа."
    if "__" in username:
        return "Ник не может содержать два подчёркивания подряд (__)."
    if username.endswith("_"):
        return "Ник не может заканчиваться на подчёркивание (_)."
    if not USERNAME_RE.match(username):
        return "Ник должен начинаться с буквы и содержать только латинские буквы, цифры и _."
    return None


async def check_tme(session: aiohttp.ClientSession, username: str) -> tuple[bool, str]:
    """Возвращает (is_taken, info)."""
    url = f"https://t.me/{username}"
    async with session.get(url, headers=HEADERS, timeout=REQUEST_TIMEOUT_SEC) as resp:
        if resp.status != 200:
            raise RuntimeError(f"t.me вернул HTTP {resp.status}")
        html = await resp.text()

    soup = BeautifulSoup(html, "html.parser")
    title_el = soup.select_one(".tgme_page_title")
    extra_el = soup.select_one(".tgme_page_extra")
    if title_el and title_el.get_text(strip=True):
        title = title_el.get_text(strip=True)
        extra = extra_el.get_text(strip=True) if extra_el else ""
        info = f"{title} ({extra})" if extra else title
        return True, info
    return False, ""


async def check_fragment(session: aiohttp.ClientSession, username: str) -> tuple[str, str]:
    """Возвращает (fragment_state, price_or_info)."""
    url = f"https://fragment.com/username/{username}"
    async with session.get(url, headers=HEADERS, timeout=REQUEST_TIMEOUT_SEC) as resp:
        if resp.status == 404:
            return "unavailable", ""
        if resp.status != 200:
            raise RuntimeError(f"fragment.com вернул HTTP {resp.status}")
        html = await resp.text()

    soup = BeautifulSoup(html, "html.parser")
    status_el = soup.select_one(".tm-section-header-status")
    status_text = status_el.get_text(" ", strip=True).lower() if status_el else ""
    price_el = soup.select_one(".table-cell-value.tm-value")
    price_text = price_el.get_text(" ", strip=True) if price_el else ""

    if "auction" in status_text:
        return "auction", price_text
    if "for sale" in status_text:
        return "for_sale", price_text
    if "available" in status_text and "unavailable" not in status_text:
        return "available", price_text
    if "sold" in status_text:
        return "sold", price_text
    return "unavailable", ""


async def check_username(session: aiohttp.ClientSession, raw_username: str) -> CheckResult:
    username = normalize_username(raw_username)
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    err = validate_username(username)
    if err:
        return CheckResult(username=username, status=UsernameStatus.INVALID, details=err, checked_at=now_iso)

    try:
        taken_tme, tme_info = await check_tme(session, username)
        if taken_tme:
            return CheckResult(
                username=username,
                status=UsernameStatus.TAKEN,
                details=f"Занят в Telegram: {tme_info}",
                checked_at=now_iso,
            )

        frag_state, frag_info = await check_fragment(session, username)
        if frag_state == "auction":
            price_note = f" (ставка: {frag_info})" if frag_info else ""
            return CheckResult(
                username=username,
                status=UsernameStatus.FRAGMENT_AUCTION,
                details=f"Идёт аукцион на Fragment{price_note}",
                checked_at=now_iso,
            )
        if frag_state == "for_sale":
            price_note = f" (цена: {frag_info})" if frag_info else ""
            return CheckResult(
                username=username,
                status=UsernameStatus.FRAGMENT_FOR_SALE,
                details=f"Выставлен на продажу на Fragment{price_note}",
                checked_at=now_iso,
            )
        if frag_state == "available":
            price_note = f" ({frag_info})" if frag_info else ""
            return CheckResult(
                username=username,
                status=UsernameStatus.FRAGMENT_AVAILABLE,
                details=f"Доступен к покупке на Fragment{price_note}",
                checked_at=now_iso,
            )
        if frag_state == "sold":
            return CheckResult(
                username=username,
                status=UsernameStatus.TAKEN,
                details="Продан как NFT-ник на Fragment (не привязан к публичному профилю).",
                checked_at=now_iso,
            )

        return CheckResult(
            username=username,
            status=UsernameStatus.LIKELY_FREE,
            details="Не найден в t.me и не продаётся на Fragment — можно попробовать занять в настройках Telegram.",
            checked_at=now_iso,
        )
    except Exception as exc:
        logger.warning("Ошибка проверки @%s: %s", username, exc)
        return CheckResult(
            username=username,
            status=UsernameStatus.ERROR,
            details=f"Не удалось проверить: {exc}",
            checked_at=now_iso,
        )


# ---------------------------------------------------------------------------
# Генератор никнеймов (случайные и тематические + фильтры)
# ---------------------------------------------------------------------------
LETTERS = "abcdefghijklmnopqrstuvwxyz"
CLEAN_LETTERS = "abcdefghiklmnoprstuvz"
DIGITS = "0123456789"

SYLLABLES = [
    "ba", "be", "bi", "bo", "bu",
    "da", "de", "di", "do", "du",
    "fa", "fe", "fi", "fo",
    "ga", "ge", "gi", "go",
    "ka", "ke", "ki", "ko", "ku",
    "la", "le", "li", "lo", "lu",
    "ma", "me", "mi", "mo", "mu",
    "na", "ne", "ni", "no", "nu",
    "pa", "pe", "pi", "po",
    "ra", "re", "ri", "ro", "ru",
    "sa", "se", "si", "so", "su",
    "ta", "te", "ti", "to", "tu",
    "va", "ve", "vi", "vo",
    "za", "ze", "zi", "zo",
]
SOFT_ENDINGS = ["n", "r", "s", "l", "k", "m", "t", "v", "x", "on", "en", "ar", "or", "is", "os", "ix", "ex", "al"]

RESERVED_WORDS = (
    "telegram",
    "admin",
    "support",
    "official",
    "security",
    "verify",
    "wallet",
    "fragment",
)

TRANSLIT_MAP = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
}

TOPIC_PRESETS: dict[str, list[str]] = {
    "crypto": ["coin", "bit", "ton", "mint", "dex", "swap", "hodl", "chain", "vault", "node", "block"],
    "крипта": ["coin", "bit", "ton", "mint", "dex", "swap", "hodl", "chain", "vault", "node", "kripta"],
    "tech": ["tech", "cyber", "byte", "data", "cloud", "sync", "core", "logic", "grid", "net", "chip", "nano"],
    "тех": ["tech", "cyber", "byte", "data", "cloud", "sync", "core", "logic", "grid", "nano"],
    "code": ["dev", "code", "git", "py", "rust", "api", "stack", "debug", "build", "algo", "script", "hack"],
    "код": ["dev", "code", "git", "py", "rust", "api", "stack", "debug", "build", "algo", "kod"],
    "ai": ["ai", "neuro", "gpt", "llm", "mind", "synth", "agent", "prompt", "tensor", "deep"],
    "нейро": ["ai", "neuro", "mind", "synth", "agent", "prompt", "deep", "neyro"],
    "gaming": ["play", "gg", "frag", "loot", "quest", "raid", "boss", "pixel", "arcade", "clan"],
    "игры": ["play", "gg", "frag", "loot", "quest", "raid", "boss", "pixel", "arcade", "game"],
    "art": ["art", "ink", "sketch", "brush", "muse", "craft", "design", "color", "frame", "pixel", "studio"],
    "арт": ["art", "ink", "sketch", "brush", "muse", "craft", "design", "frame", "studio"],
    "music": ["beat", "sound", "wave", "tune", "bass", "synth", "echo", "vinyl", "track", "tempo", "lofi"],
    "музыка": ["beat", "sound", "wave", "tune", "bass", "synth", "echo", "vinyl", "track", "lofi"],
    "space": ["astro", "nova", "orbit", "luna", "star", "void", "cosmos", "solar", "nebula", "pulsar", "mars"],
    "космос": ["astro", "nova", "orbit", "luna", "star", "void", "cosmos", "solar", "nebula", "mars"],
    "dark": ["nox", "void", "shadow", "grim", "dusk", "raven", "abyss", "obsidian", "onyx", "night", "ghost"],
    "ночь": ["nox", "void", "shadow", "dusk", "raven", "onyx", "night", "luna", "ghost"],
    "shop": ["shop", "store", "mart", "deal", "drop", "brand", "goods", "market", "craft", "box"],
    "магазин": ["shop", "store", "mart", "deal", "drop", "brand", "market", "box"],
}

PREFIXES = [
    "neo", "pro", "zen", "lux", "vex", "my", "go", "get",
    "try", "hey", "top", "pure", "real", "true", "hyper", "mini", "meta",
]
SUFFIXES = [
    "ly", "ify", "ix", "ex", "on", "io", "hq", "lab", "hub", "box",
    "zone", "flow", "wave", "core", "base", "spot", "craft", "mind",
]


def transliterate_topic(raw: str) -> str:
    out = []
    for ch in raw.lower():
        if ch in TRANSLIT_MAP:
            out.append(TRANSLIT_MAP[ch])
        elif ch in LETTERS or ch in DIGITS or ch == "_":
            out.append(ch)
    cleaned = re.sub(r"_+", "_", "".join(out)).strip("_")
    return cleaned


def is_usable_generated_username(cand: str) -> bool:
    if validate_username(cand) is not None:
        return False
    # Ники на ...bot доступны только ботам через @BotFather, а не аккаунтам/каналам
    if cand.endswith("bot"):
        return False
    if any(word in cand for word in RESERVED_WORDS):
        return False
    return True


def _random_pronounceable(target_len: int) -> str:
    parts: list[str] = []
    while len("".join(parts)) < target_len:
        parts.append(random.choice(SYLLABLES))
    word = "".join(parts)
    if len(word) > target_len:
        word = word[:target_len]
    if len(word) == target_len and target_len >= 5 and random.random() < 0.45:
        ending = random.choice(SOFT_ENDINGS)
        if len(ending) < target_len - 2:
            word = word[: target_len - len(ending)] + ending
    return word


def _random_plain(target_len: int) -> str:
    return random.choice(CLEAN_LETTERS) + "".join(random.choice(CLEAN_LETTERS) for _ in range(target_len - 1))


def _apply_optional_decorations(base: str, f: GenFilter) -> str:
    name = base

    if f.allow_underscore and len(name) >= 4 and "_" not in name and len(name) < f.max_len:
        if random.random() < 0.45:
            pos = random.randint(2, len(name) - 2)
            candidate = name[:pos] + "_" + name[pos:]
            if len(candidate) <= f.max_len:
                name = candidate

    if f.allow_digits and len(name) < f.max_len and random.random() < 0.55:
        max_digits = min(3, f.max_len - len(name))
        if max_digits >= 1:
            d_count = random.randint(1, max_digits)
            digits_str = "".join(random.choice(DIGITS) for _ in range(d_count))
            if f.allow_underscore and len(name) + d_count + 1 <= f.max_len and random.random() < 0.35:
                name = f"{name}_{digits_str}"
            else:
                name = f"{name}{digits_str}"

    return name


def generate_candidate(f: GenFilter, topic: str = "") -> Optional[str]:
    topic_clean = topic.strip().lower()
    if topic_clean:
        words = [w for w in re.split(r"[\s,;]+", topic_clean) if w]
        roots: list[str] = []
        for w in words:
            if w in TOPIC_PRESETS:
                roots.extend(TOPIC_PRESETS[w])
            tr = transliterate_topic(w)
            if tr and tr[0] in LETTERS:
                roots.append(tr)
        if not roots:
            roots = [transliterate_topic(topic_clean)]
        roots = [r for r in roots if r and r[0] in LETTERS]
        if not roots:
            return None

        root = random.choice(roots)
        sep = "_" if (f.allow_underscore and random.random() < 0.4) else ""
        mode = random.choice(["root_suffix", "prefix_root", "root_syl", "root_only"])

        if mode == "root_suffix":
            cand = f"{root}{sep}{random.choice(SUFFIXES)}"
        elif mode == "prefix_root":
            cand = f"{random.choice(PREFIXES)}{sep}{root}"
        elif mode == "root_syl":
            tail_len = random.randint(2, 4)
            cand = f"{root}{sep}{_random_pronounceable(tail_len)}"
        else:
            cand = root

        cand = _apply_optional_decorations(cand, f)
        if len(cand) > f.max_len:
            cand = cand[: f.max_len].rstrip("_")
        if len(cand) < f.min_len:
            pad_len = f.min_len - len(cand)
            if f.allow_digits and random.random() < 0.4:
                cand += "".join(random.choice(DIGITS) for _ in range(pad_len))
            else:
                cand += _random_pronounceable(pad_len)
    else:
        target_len = random.randint(f.min_len, f.max_len)
        digit_tail = 0
        if f.allow_digits and target_len >= 6 and random.random() < 0.45:
            digit_tail = random.randint(1, min(3, target_len - 5))
        letter_len = target_len - digit_tail
        cand = _random_pronounceable(letter_len) if f.pronounceable else _random_plain(letter_len)
        if f.allow_underscore and letter_len >= 6 and random.random() < 0.35:
            pos = random.randint(2, letter_len - 3)
            cand = cand[:pos] + "_" + cand[pos + 1 :]
        if digit_tail:
            cand += "".join(random.choice(DIGITS) for _ in range(digit_tail))

    if not is_usable_generated_username(cand):
        return None
    if not (f.min_len <= len(cand) <= f.max_len):
        return None
    if not f.allow_digits and any(ch.isdigit() for ch in cand):
        return None
    if not f.allow_underscore and "_" in cand:
        return None
    return cand


async def find_free_usernames(
    session: aiohttp.ClientSession,
    f: GenFilter,
    topic: str = "",
    target_count: int = GEN_TARGET_FREE_COUNT,
    max_attempts: int = GEN_MAX_ATTEMPTS,
) -> tuple[list[CheckResult], int]:
    """Генерирует кандидатов и проверяет их, возвращая (список свободных, всего проверено)."""
    found: list[CheckResult] = []
    seen: set[str] = set()
    checked = 0
    candidate_tries = 0

    while len(found) < target_count and checked < max_attempts and candidate_tries < max_attempts * 5:
        candidate_tries += 1
        cand = generate_candidate(f, topic)
        if not cand or cand in seen:
            continue
        seen.add(cand)

        res = await check_username(session, cand)
        checked += 1
        if res.status == UsernameStatus.LIKELY_FREE:
            found.append(res)
        await asyncio.sleep(GEN_CHECK_DELAY_SEC)

    return found, checked


# ---------------------------------------------------------------------------
# База данных SQLite
# ---------------------------------------------------------------------------
def init_db() -> None:
    with closing(sqlite3.connect(DB_PATH)) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS watches (
                user_id INTEGER NOT NULL,
                username TEXT NOT NULL,
                last_status TEXT NOT NULL,
                last_details TEXT NOT NULL,
                last_checked TEXT NOT NULL,
                PRIMARY KEY (user_id, username)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS user_settings (
                user_id INTEGER PRIMARY KEY,
                interval_minutes INTEGER NOT NULL DEFAULT 5
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS gen_settings (
                user_id INTEGER PRIMARY KEY,
                min_len INTEGER NOT NULL DEFAULT 5,
                max_len INTEGER NOT NULL DEFAULT 10,
                allow_digits INTEGER NOT NULL DEFAULT 0,
                allow_underscore INTEGER NOT NULL DEFAULT 0,
                pronounceable INTEGER NOT NULL DEFAULT 1,
                last_topic TEXT NOT NULL DEFAULT ''
            )
            """
        )
        conn.commit()


def upsert_watch(user_id: int, res: CheckResult) -> None:
    with closing(sqlite3.connect(DB_PATH)) as conn:
        conn.execute(
            """
            INSERT INTO watches (user_id, username, last_status, last_details, last_checked)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_id, username) DO UPDATE SET
                last_status = excluded.last_status,
                last_details = excluded.last_details,
                last_checked = excluded.last_checked
            """,
            (user_id, res.username, res.status.value, res.details, res.checked_at),
        )
        conn.commit()


def remove_watch(user_id: int, username: str) -> bool:
    with closing(sqlite3.connect(DB_PATH)) as conn:
        cur = conn.execute(
            "DELETE FROM watches WHERE user_id = ? AND username = ?",
            (user_id, normalize_username(username)),
        )
        conn.commit()
        return cur.rowcount > 0


def get_user_watches(user_id: int) -> list[tuple[str, str, str, str]]:
    with closing(sqlite3.connect(DB_PATH)) as conn:
        cur = conn.execute(
            """
            SELECT username, last_status, last_details, last_checked
            FROM watches
            WHERE user_id = ?
            ORDER BY username
            """,
            (user_id,),
        )
        return cur.fetchall()


def get_all_watches() -> list[tuple[int, str, str]]:
    with closing(sqlite3.connect(DB_PATH)) as conn:
        cur = conn.execute("SELECT user_id, username, last_status FROM watches")
        return cur.fetchall()


def set_user_interval(user_id: int, minutes: int) -> None:
    with closing(sqlite3.connect(DB_PATH)) as conn:
        conn.execute(
            """
            INSERT INTO user_settings (user_id, interval_minutes)
            VALUES (?, ?)
            ON CONFLICT(user_id) DO UPDATE SET interval_minutes = excluded.interval_minutes
            """,
            (user_id, minutes),
        )
        conn.commit()


def get_user_interval(user_id: int) -> int:
    with closing(sqlite3.connect(DB_PATH)) as conn:
        cur = conn.execute("SELECT interval_minutes FROM user_settings WHERE user_id = ?", (user_id,))
        row = cur.fetchone()
        return row[0] if row else DEFAULT_INTERVAL_MINUTES


def get_gen_filter(user_id: int) -> GenFilter:
    with closing(sqlite3.connect(DB_PATH)) as conn:
        cur = conn.execute(
            """
            SELECT min_len, max_len, allow_digits, allow_underscore, pronounceable, last_topic
            FROM gen_settings
            WHERE user_id = ?
            """,
            (user_id,),
        )
        row = cur.fetchone()
        if not row:
            return GenFilter()
        return GenFilter(
            min_len=row[0],
            max_len=row[1],
            allow_digits=bool(row[2]),
            allow_underscore=bool(row[3]),
            pronounceable=bool(row[4]),
            last_topic=row[5] or "",
        )


def save_gen_filter(user_id: int, f: GenFilter) -> None:
    with closing(sqlite3.connect(DB_PATH)) as conn:
        conn.execute(
            """
            INSERT INTO gen_settings (
                user_id, min_len, max_len, allow_digits, allow_underscore, pronounceable, last_topic
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                min_len = excluded.min_len,
                max_len = excluded.max_len,
                allow_digits = excluded.allow_digits,
                allow_underscore = excluded.allow_underscore,
                pronounceable = excluded.pronounceable,
                last_topic = excluded.last_topic
            """,
            (
                user_id,
                f.min_len,
                f.max_len,
                int(f.allow_digits),
                int(f.allow_underscore),
                int(f.pronounceable),
                f.last_topic,
            ),
        )
        conn.commit()


# ---------------------------------------------------------------------------
# Форматирование и клавиатуры
# ---------------------------------------------------------------------------
def format_result_message(res: CheckResult) -> str:
    return (
        f"<b>@{res.username}</b>\n"
        f"Статус: {res.badge}\n"
        f"{res.details}\n\n"
        f"🔗 <a href='https://t.me/{res.username}'>t.me/{res.username}</a> · "
        f"<a href='https://fragment.com/username/{res.username}'>Fragment</a>\n"
        f"<i>Проверено: {res.checked_at}</i>"
    )


def format_filter_summary(f: GenFilter) -> str:
    digits_txt = "разрешены" if f.allow_digits else "нет"
    under_txt = "разрешено" if f.allow_underscore else "нет"
    style_txt = "благозвучные" if f.pronounceable else "любые"
    return (
        f"Длина: <b>{f.min_len}–{f.max_len}</b> · "
        f"Цифры: <b>{digits_txt}</b> · "
        f"Подчёркивание _: <b>{under_txt}</b> · "
        f"Стиль: <b>{style_txt}</b>"
    )


def watch_keyboard(username: str, is_watched: bool) -> InlineKeyboardMarkup:
    buttons = [
        [InlineKeyboardButton(text="🔄 Проверить сейчас", callback_data=f"recheck:{username}")],
    ]
    if is_watched:
        buttons.append([InlineKeyboardButton(text="🗑 Убрать из отслеживания", callback_data=f"unwatch:{username}")])
    else:
        buttons.append([InlineKeyboardButton(text="👀 Отслеживать", callback_data=f"watch:{username}")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def filters_keyboard(f: GenFilter) -> InlineKeyboardMarkup:
    len_presets = [(5, 6), (5, 8), (5, 10), (7, 14), (5, 32)]
    len_row = [
        InlineKeyboardButton(
            text=f"{'✅ ' if (f.min_len, f.max_len) == (lo, hi) else ''}{lo}-{hi}",
            callback_data=f"gf:len:{lo}:{hi}",
        )
        for lo, hi in len_presets
    ]
    return InlineKeyboardMarkup(
        inline_keyboard=[
            len_row,
            [
                InlineKeyboardButton(
                    text=f"Цифры: {'ВКЛ ✅' if f.allow_digits else 'ВЫКЛ'}",
                    callback_data="gf:toggle:digits",
                ),
                InlineKeyboardButton(
                    text=f"Символ _: {'ВКЛ ✅' if f.allow_underscore else 'ВЫКЛ'}",
                    callback_data="gf:toggle:under",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=f"Стиль: {'Благозвучные' if f.pronounceable else 'Любые буквы'}",
                    callback_data="gf:toggle:style",
                )
            ],
            [
                InlineKeyboardButton(text="🎲 Сгенерировать случайные", callback_data="gen:random"),
            ],
        ]
    )


def generated_keyboard(results: list[CheckResult]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for res in results:
        rows.append(
            [InlineKeyboardButton(text=f"👀 Отслеживать @{res.username}", callback_data=f"genwatch:{res.username}")]
        )
    rows.append(
        [
            InlineKeyboardButton(text="🎲 Ещё варианты", callback_data="gen:more"),
            InlineKeyboardButton(text="⚙️ Фильтры", callback_data="gen:filters"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def is_user_watching(user_id: int, username: str) -> bool:
    watches = get_user_watches(user_id)
    target = normalize_username(username)
    return any(w[0] == target for w in watches)


# ---------------------------------------------------------------------------
# Хендлеры бота
# ---------------------------------------------------------------------------
router = Router()


@router.message(Command("start", "help"))
async def cmd_start(message: Message) -> None:
    text = (
        "Привет! Я бесплатно проверяю, отслеживаю и подбираю свободные никнеймы в Telegram.\n\n"
        "<b>Проверка и отслеживание:</b>\n"
        "• Просто отправь <code>@username</code> — мгновенная проверка\n"
        "• <code>/check username</code> — проверить ник\n"
        "• <code>/watch username</code> — добавить в отслеживание\n"
        "• <code>/unwatch username</code> — удалить из отслеживания\n"
        "• <code>/list</code> — список отслеживаемых ников\n"
        "• <code>/interval 5</code> — интервал автопроверки в минутах (от 1)\n\n"
        "<b>Генератор свободных ников:</b>\n"
        "• <code>/gen</code> — случайные свободные ники\n"
        "• <code>/gen crypto</code> (или любая тема: <code>космос</code>, <code>fox</code>, <code>music</code>) — ники по теме\n"
        "• <code>/filters</code> — настроить длину, цифры, <code>_</code> и стиль"
    )
    await message.answer(text, parse_mode="HTML")


@router.message(Command("filters"))
async def cmd_filters(message: Message) -> None:
    f = get_gen_filter(message.from_user.id)
    await message.answer(
        "<b>⚙️ Фильтры генератора ников</b>\n\n"
        + format_filter_summary(f)
        + "\n\nДля генерации по теме отправь <code>/gen тема</code> (например, <code>/gen space</code> или <code>/gen арт</code>).",
        parse_mode="HTML",
        reply_markup=filters_keyboard(f),
    )


@router.message(Command("gen"))
async def cmd_gen(message: Message, command: CommandObject, http_session: aiohttp.ClientSession) -> None:
    topic = (command.args or "").strip()
    f = get_gen_filter(message.from_user.id)
    f.last_topic = topic
    save_gen_filter(message.from_user.id, f)

    label = f"по теме «<b>{topic}</b>»" if topic else "случайных свободных"
    wait_msg = await message.answer(f"🔍 Подбираю и проверяю варианты ({label})...", parse_mode="HTML")

    results, checked = await find_free_usernames(http_session, f, topic=topic)
    if not results:
        await wait_msg.edit_text(
            f"Не удалось найти свободные варианты ({label}) за {checked} проверок.\n"
            f"Попробуй смягчить фильтры (например, увеличить длину или разрешить цифры / <code>_</code>).\n\n"
            + format_filter_summary(f),
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(text="🎲 Попробовать снова", callback_data="gen:more"),
                        InlineKeyboardButton(text="⚙️ Фильтры", callback_data="gen:filters"),
                    ]
                ]
            ),
        )
        return

    lines = [
        f"✨ <b>Свободные ники</b> ({label}, проверено {checked}):\n",
        *[f"• <code>@{r.username}</code> ({len(r.username)} симв.)" for r in results],
        "",
        format_filter_summary(f),
    ]
    await wait_msg.edit_text(
        "\n".join(lines),
        parse_mode="HTML",
        reply_markup=generated_keyboard(results),
    )


@router.message(Command("check"))
async def cmd_check(message: Message, command: CommandObject, http_session: aiohttp.ClientSession) -> None:
    if not command.args:
        await message.answer("Укажи ник после команды, например: <code>/check durov</code>", parse_mode="HTML")
        return
    res = await check_username(http_session, command.args)
    watched = is_user_watching(message.from_user.id, res.username)
    kb = watch_keyboard(res.username, watched) if res.status != UsernameStatus.INVALID else None
    await message.answer(format_result_message(res), parse_mode="HTML", disable_web_page_preview=True, reply_markup=kb)


@router.message(Command("watch"))
async def cmd_watch(message: Message, command: CommandObject, http_session: aiohttp.ClientSession) -> None:
    if not command.args:
        await message.answer("Укажи ник, например: <code>/watch my_cool_nick</code>", parse_mode="HTML")
        return
    res = await check_username(http_session, command.args)
    if res.status == UsernameStatus.INVALID:
        await message.answer(format_result_message(res), parse_mode="HTML", disable_web_page_preview=True)
        return
    upsert_watch(message.from_user.id, res)
    await message.answer(
        f"✅ Ник <b>@{res.username}</b> добавлен в отслеживание.\n\n" + format_result_message(res),
        parse_mode="HTML",
        disable_web_page_preview=True,
        reply_markup=watch_keyboard(res.username, True),
    )


@router.message(Command("unwatch"))
async def cmd_unwatch(message: Message, command: CommandObject) -> None:
    if not command.args:
        await message.answer("Укажи ник, например: <code>/unwatch my_cool_nick</code>", parse_mode="HTML")
        return
    username = normalize_username(command.args)
    if remove_watch(message.from_user.id, username):
        await message.answer(f"🗑 Ник <b>@{username}</b> удалён из отслеживания.", parse_mode="HTML")
    else:
        await message.answer(f"Ник <b>@{username}</b> не найден в твоём списке.", parse_mode="HTML")


@router.message(Command("list"))
async def cmd_list(message: Message) -> None:
    watches = get_user_watches(message.from_user.id)
    interval = get_user_interval(message.from_user.id)
    if not watches:
        await message.answer(
            "Список отслеживания пуст. Отправь <code>/watch username</code> или нажми кнопку под проверкой.",
            parse_mode="HTML",
        )
        return

    lines = [f"<b>Отслеживаемые ники</b> (интервал: {interval} мин.):\n"]
    buttons = []
    for username, status_val, _, checked_at in watches:
        try:
            badge = CheckResult(username, UsernameStatus(status_val), "", checked_at).badge
        except ValueError:
            badge = status_val
        lines.append(f"• <b>@{username}</b> — {badge} <i>({checked_at})</i>")
        buttons.append([InlineKeyboardButton(text=f"🔄 @{username}", callback_data=f"recheck:{username}")])

    await message.answer(
        "\n".join(lines),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )


@router.message(Command("interval"))
async def cmd_interval(message: Message, command: CommandObject) -> None:
    if not command.args or not command.args.strip().isdigit():
        current = get_user_interval(message.from_user.id)
        await message.answer(
            f"Текущий интервал: <b>{current} мин.</b>\nЧтобы изменить, отправь, например: <code>/interval 3</code>",
            parse_mode="HTML",
        )
        return
    minutes = max(MIN_INTERVAL_MINUTES, int(command.args.strip()))
    set_user_interval(message.from_user.id, minutes)
    await message.answer(f"⏱ Интервал автопроверки установлен: <b>{minutes} мин.</b>", parse_mode="HTML")


@router.callback_query(F.data.startswith("gf:"))
async def cb_gen_filter(callback: CallbackQuery) -> None:
    parts = callback.data.split(":")
    f = get_gen_filter(callback.from_user.id)

    if parts[1] == "len" and len(parts) == 4:
        f.min_len = int(parts[2])
        f.max_len = int(parts[3])
    elif parts[1] == "toggle" and len(parts) == 3:
        if parts[2] == "digits":
            f.allow_digits = not f.allow_digits
        elif parts[2] == "under":
            f.allow_underscore = not f.allow_underscore
        elif parts[2] == "style":
            f.pronounceable = not f.pronounceable

    save_gen_filter(callback.from_user.id, f)
    await callback.message.edit_text(
        "<b>⚙️ Фильтры генератора ников</b>\n\n"
        + format_filter_summary(f)
        + "\n\nДля генерации по теме отправь <code>/gen тема</code> (например, <code>/gen space</code> или <code>/gen арт</code>).",
        parse_mode="HTML",
        reply_markup=filters_keyboard(f),
    )
    await callback.answer("Фильтры обновлены")


@router.callback_query(F.data == "gen:filters")
async def cb_open_filters(callback: CallbackQuery) -> None:
    f = get_gen_filter(callback.from_user.id)
    await callback.message.answer(
        "<b>⚙️ Фильтры генератора ников</b>\n\n"
        + format_filter_summary(f)
        + "\n\nДля генерации по теме отправь <code>/gen тема</code>.",
        parse_mode="HTML",
        reply_markup=filters_keyboard(f),
    )
    await callback.answer()


@router.callback_query(F.data.in_({"gen:random", "gen:more"}))
async def cb_gen_run(callback: CallbackQuery, http_session: aiohttp.ClientSession) -> None:
    f = get_gen_filter(callback.from_user.id)
    if callback.data == "gen:random":
        f.last_topic = ""
        save_gen_filter(callback.from_user.id, f)

    topic = f.last_topic
    label = f"по теме «<b>{topic}</b>»" if topic else "случайных свободных"
    await callback.answer("Ищу свободные ники...")
    wait_msg = await callback.message.answer(f"🔍 Подбираю и проверяю варианты ({label})...", parse_mode="HTML")

    results, checked = await find_free_usernames(http_session, f, topic=topic)
    if not results:
        await wait_msg.edit_text(
            f"Не удалось найти свободные варианты ({label}) за {checked} проверок.\n"
            f"Попробуй смягчить фильтры.\n\n"
            + format_filter_summary(f),
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(text="🎲 Попробовать снова", callback_data="gen:more"),
                        InlineKeyboardButton(text="⚙️ Фильтры", callback_data="gen:filters"),
                    ]
                ]
            ),
        )
        return

    lines = [
        f"✨ <b>Свободные ники</b> ({label}, проверено {checked}):\n",
        *[f"• <code>@{r.username}</code> ({len(r.username)} симв.)" for r in results],
        "",
        format_filter_summary(f),
    ]
    await wait_msg.edit_text(
        "\n".join(lines),
        parse_mode="HTML",
        reply_markup=generated_keyboard(results),
    )


@router.callback_query(F.data.startswith("genwatch:"))
async def cb_gen_watch(callback: CallbackQuery, http_session: aiohttp.ClientSession) -> None:
    username = callback.data.split(":", 1)[1]
    res = await check_username(http_session, username)
    upsert_watch(callback.from_user.id, res)
    await callback.message.answer(
        f"✅ Ник <b>@{res.username}</b> добавлен в отслеживание.\n\n" + format_result_message(res),
        parse_mode="HTML",
        disable_web_page_preview=True,
        reply_markup=watch_keyboard(res.username, True),
    )
    await callback.answer(f"@{username} добавлен в отслеживание")


@router.callback_query(F.data.startswith("recheck:"))
async def cb_recheck(callback: CallbackQuery, http_session: aiohttp.ClientSession) -> None:
    username = callback.data.split(":", 1)[1]
    res = await check_username(http_session, username)
    watched = is_user_watching(callback.from_user.id, username)
    if watched and res.status != UsernameStatus.ERROR:
        upsert_watch(callback.from_user.id, res)
    await callback.message.edit_text(
        format_result_message(res),
        parse_mode="HTML",
        disable_web_page_preview=True,
        reply_markup=watch_keyboard(username, watched),
    )
    await callback.answer("Обновлено")


@router.callback_query(F.data.startswith("watch:"))
async def cb_watch(callback: CallbackQuery, http_session: aiohttp.ClientSession) -> None:
    username = callback.data.split(":", 1)[1]
    res = await check_username(http_session, username)
    upsert_watch(callback.from_user.id, res)
    await callback.message.edit_reply_markup(reply_markup=watch_keyboard(username, True))
    await callback.answer(f"@{username} добавлен в отслеживание")


@router.callback_query(F.data.startswith("unwatch:"))
async def cb_unwatch(callback: CallbackQuery) -> None:
    username = callback.data.split(":", 1)[1]
    remove_watch(callback.from_user.id, username)
    await callback.message.edit_reply_markup(reply_markup=watch_keyboard(username, False))
    await callback.answer(f"@{username} удалён из отслеживания")


@router.message(F.text & ~F.text.startswith("/"))
async def handle_plain_username(message: Message, http_session: aiohttp.ClientSession) -> None:
    candidate = message.text.strip().split()[0]
    res = await check_username(http_session, candidate)
    watched = is_user_watching(message.from_user.id, res.username)
    kb = watch_keyboard(res.username, watched) if res.status != UsernameStatus.INVALID else None
    await message.answer(format_result_message(res), parse_mode="HTML", disable_web_page_preview=True, reply_markup=kb)


# ---------------------------------------------------------------------------
# Фоновый мониторинг и health-check сервер для Render
# ---------------------------------------------------------------------------
async def start_health_server(port: int) -> web.AppRunner:
    async def health(_request: web.Request) -> web.Response:
        return web.Response(text="OK")

    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/healthz", health)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    logger.info("HTTP health-check сервер запущен на порту %s", port)
    return runner


async def monitor_loop(bot: Bot, http_session: aiohttp.ClientSession) -> None:
    last_run_per_user: dict[int, float] = {}
    loop = asyncio.get_running_loop()

    while True:
        try:
            now = loop.time()
            watches = get_all_watches()

            by_user: dict[int, list[tuple[str, str]]] = {}
            for user_id, username, prev_status in watches:
                by_user.setdefault(user_id, []).append((username, prev_status))

            for user_id, items in by_user.items():
                interval_sec = get_user_interval(user_id) * 60
                if now - last_run_per_user.get(user_id, 0.0) < interval_sec:
                    continue
                last_run_per_user[user_id] = now

                for username, prev_status in items:
                    res = await check_username(http_session, username)
                    if res.status == UsernameStatus.ERROR:
                        await asyncio.sleep(DELAY_BETWEEN_CHECKS_SEC)
                        continue

                    upsert_watch(user_id, res)

                    if res.status.value != prev_status:
                        prefix = (
                            "🎉 <b>Ник освободился!</b>\n"
                            if res.status == UsernameStatus.LIKELY_FREE
                            else "🔔 <b>Изменился статус ника</b>\n"
                        )
                        try:
                            await bot.send_message(
                                chat_id=user_id,
                                text=prefix + format_result_message(res),
                                parse_mode="HTML",
                                disable_web_page_preview=True,
                                reply_markup=watch_keyboard(username, True),
                            )
                        except Exception as send_exc:
                            logger.warning("Не удалось отправить уведомление %s: %s", user_id, send_exc)

                    await asyncio.sleep(DELAY_BETWEEN_CHECKS_SEC)
        except Exception as exc:
            logger.exception("Ошибка в фоновом цикле мониторинга: %s", exc)

        await asyncio.sleep(15)


# ---------------------------------------------------------------------------
# Точка входа
# ---------------------------------------------------------------------------
async def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError(
            "Не задана переменная окружения BOT_TOKEN. "
            "Получите токен у @BotFather и запустите: BOT_TOKEN='...' python username_monitor_bot.py"
        )

    init_db()
    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher()
    dp.include_router(router)

    health_runner: Optional[web.AppRunner] = None
    if PORT.isdigit():
        health_runner = await start_health_server(int(PORT))

    async with aiohttp.ClientSession() as http_session:
        monitor_task = asyncio.create_task(monitor_loop(bot, http_session))
        try:
            logger.info("Бот запущен.")
            await dp.start_polling(bot, http_session=http_session)
        finally:
            monitor_task.cancel()
            if health_runner is not None:
                await health_runner.cleanup()
            await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
