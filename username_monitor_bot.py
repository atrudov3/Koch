"""
Telegram Username Monitor Bot (бесплатный аналог для отслеживания свободных ников).

Зависимости:
    pip install aiogram>=3.10 aiohttp beautifulsoup4

Локальный запуск:
    export BOT_TOKEN="123456:ABC-DEF..."
    python username_monitor_bot.py

Запуск на Render (Free Web Service):
    Бот автоматически поднимает HTTP-сервер на порту $PORT (если переменная задана),
    чтобы проходить health-check Render (/ и /healthz -> 200 OK).

Как работает проверка:
1. Валидация формата Telegram username (5–32 символа, латиница, цифры, _, не заканчивается на _).
2. Проверка https://t.me/<username> — определяет, занят ли ник пользователем, каналом, группой или ботом.
3. Проверка https://fragment.com/username/<username> — определяет, выставлен ли ник на аукцион/продажу как NFT на Fragment.
   Если ник не занят в t.me и не продаётся на Fragment, бот помечает его как «вероятно свободен»
   (исключение — редкие системно зарезервированные Telegram слова).
"""

import asyncio
import logging
import os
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


def watch_keyboard(username: str, is_watched: bool) -> InlineKeyboardMarkup:
    buttons = [
        [InlineKeyboardButton(text="🔄 Проверить сейчас", callback_data=f"recheck:{username}")],
    ]
    if is_watched:
        buttons.append([InlineKeyboardButton(text="🗑 Убрать из отслеживания", callback_data=f"unwatch:{username}")])
    else:
        buttons.append([InlineKeyboardButton(text="👀 Отслеживать", callback_data=f"watch:{username}")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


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
        "Привет! Я бесплатно проверяю и отслеживаю доступность никнеймов в Telegram.\n\n"
        "<b>Команды:</b>\n"
        "• Просто отправь <code>@username</code> — мгновенная проверка\n"
        "• <code>/check username</code> — проверить ник\n"
        "• <code>/watch username</code> — добавить в отслеживание\n"
        "• <code>/unwatch username</code> — удалить из отслеживания\n"
        "• <code>/list</code> — список отслеживаемых ников\n"
        "• <code>/interval 5</code> — интервал автопроверки в минутах (от 1)"
    )
    await message.answer(text, parse_mode="HTML")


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
