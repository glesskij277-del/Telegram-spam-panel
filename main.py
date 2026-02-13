import asyncio
import json
import logging
import os
import random
from typing import Any, Optional
from urllib.parse import urlparse

from aiogram import Bot, Dispatcher, types
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramNetworkError,
    TelegramUnauthorizedError,
)
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from telethon import TelegramClient
from telethon.errors import FloodWaitError, RPCError
from telethon.tl.functions.channels import JoinChannelRequest
from telethon.tl.functions.messages import ImportChatInviteRequest

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)

CHATS_FILE = "chats.json"
GLOBAL_FILE = "global_config.json"
PRIVATE_CONFIG_FILE = "private_config.json"

# Значения по умолчанию
DEFAULT_CHAT_DELAY = 21600  # 6 часов
DEFAULT_CHAT_JITTER_MIN = 60
DEFAULT_CHAT_JITTER_MAX = 180

DEFAULT_GLOBAL_CONFIG: dict[str, Any] = {
    "account_spam_enabled": False,
    "account_spam_delay": DEFAULT_CHAT_DELAY,
    "account_spam_jitter_min": 60,
    "account_spam_jitter_max": 180,
    "check_depth": 30,
    # When forwarding from "Saved Messages", pick randomly from the last N messages.
    "saved_pick_last_n": 3,
    # Avoid sending the same Saved message twice in a row to the same chat when possible.
    "saved_avoid_repeat": True,
}


class States(StatesGroup):
    awaiting_chat_ids = State()
    awaiting_delay = State()


def default_chat_config() -> dict[str, Any]:
    return {
        "enabled": False,
        "delay": DEFAULT_CHAT_DELAY,
        "jitter_min": DEFAULT_CHAT_JITTER_MIN,
        "jitter_max": DEFAULT_CHAT_JITTER_MAX,
    }


def is_admin(user_id: int) -> bool:
    return user_id == ADMIN_ID


def save_json(path: str, data: Any) -> None:
    with open(path, "w", encoding="utf-8") as file:
        json.dump(data, file, ensure_ascii=False, indent=2)


def load_json(path: str, default: Any) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as file:
            return json.load(file)
    except Exception:
        save_json(path, default)
        return default


def load_json_optional(path: str, default: Any) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as file:
            return json.load(file)
    except FileNotFoundError:
        return default
    except Exception:
        return default


def clamp_int(value: Any, fallback: int, min_value: int = 0) -> int:
    try:
        return max(min_value, int(value))
    except (TypeError, ValueError):
        return fallback


def require_runtime_config() -> tuple[int, str, str, str, int, str]:
    """
    Reads config from ENV (preferred) or PRIVATE_CONFIG_FILE and validates it.
    Returns: api_id, api_hash, bot_token, phone, admin_id, session_file
    """
    private = load_json_optional(PRIVATE_CONFIG_FILE, {})
    if not isinstance(private, dict):
        private = {}

    def pick_env_or_private(env_name: str, private_key: str) -> str:
        return (os.getenv(env_name) or str(private.get(private_key) or "")).strip()

    api_id = clamp_int(pick_env_or_private("API_ID", "api_id"), 0, 0)
    api_hash = pick_env_or_private("API_HASH", "api_hash")
    bot_token = pick_env_or_private("BOT_TOKEN", "bot_token")
    phone = pick_env_or_private("PHONE", "phone")
    admin_id = clamp_int(pick_env_or_private("ADMIN_ID", "admin_id"), 0, 0)
    session_file = pick_env_or_private("SESSION_FILE", "session_file") or "session"

    missing: list[str] = []
    if not api_id:
        missing.append("API_ID")
    if not api_hash:
        missing.append("API_HASH")
    if not bot_token:
        missing.append("BOT_TOKEN")
    if not phone:
        missing.append("PHONE")
    if not admin_id:
        missing.append("ADMIN_ID")

    if missing:
        raise SystemExit(
            "Missing required settings: "
            + ", ".join(missing)
            + ". Set them via ENV or private_config.json (see README.md)."
        )

    return api_id, api_hash, bot_token, phone, admin_id, session_file


def normalize_jitter(min_jitter: int, max_jitter: int) -> tuple[int, int]:
    left = max(0, min_jitter)
    right = max(0, max_jitter)
    if left > right:
        left, right = right, left
    return left, right


def with_jitter(base_delay: int, jitter_min: int, jitter_max: int) -> int:
    jitter_min, jitter_max = normalize_jitter(jitter_min, jitter_max)
    return max(1, base_delay) + random.randint(jitter_min, jitter_max)


def parse_delay_input(raw: str, current_cfg: dict[str, Any]) -> tuple[int, int, int]:
    """
    Форматы:
      1) "1200"
      2) "1200 60 180"
    """
    parts = [p for p in raw.replace(",", " ").split() if p]
    if len(parts) not in (1, 3):
        raise ValueError("format")

    base = clamp_int(parts[0], fallback=DEFAULT_CHAT_DELAY, min_value=1)
    if len(parts) == 1:
        jmin = clamp_int(current_cfg.get("jitter_min"), DEFAULT_CHAT_JITTER_MIN, 0)
        jmax = clamp_int(current_cfg.get("jitter_max"), DEFAULT_CHAT_JITTER_MAX, 0)
    else:
        jmin = clamp_int(parts[1], DEFAULT_CHAT_JITTER_MIN, 0)
        jmax = clamp_int(parts[2], DEFAULT_CHAT_JITTER_MAX, 0)

    jmin, jmax = normalize_jitter(jmin, jmax)
    return base, jmin, jmax


def normalize_chat(chat_cfg: dict[str, Any] | None) -> dict[str, Any]:
    merged = default_chat_config()
    if isinstance(chat_cfg, dict):
        merged.update(chat_cfg)

    merged["enabled"] = bool(merged.get("enabled", False))
    merged["delay"] = clamp_int(merged.get("delay"), DEFAULT_CHAT_DELAY, 1)
    merged["jitter_min"] = clamp_int(
        merged.get("jitter_min"), DEFAULT_CHAT_JITTER_MIN, 0
    )
    merged["jitter_max"] = clamp_int(
        merged.get("jitter_max"), DEFAULT_CHAT_JITTER_MAX, 0
    )
    merged["jitter_min"], merged["jitter_max"] = normalize_jitter(
        merged["jitter_min"], merged["jitter_max"]
    )
    # We don't use per-chat text/media anymore (forwarding from Saved Messages).
    merged.pop("text", None)
    merged.pop("media_path", None)
    return merged


def normalize_global(cfg: dict[str, Any] | None) -> dict[str, Any]:
    merged = dict(DEFAULT_GLOBAL_CONFIG)
    if isinstance(cfg, dict):
        merged.update(cfg)

    merged["account_spam_enabled"] = bool(merged.get("account_spam_enabled", False))
    merged["account_spam_delay"] = clamp_int(
        merged.get("account_spam_delay"), DEFAULT_GLOBAL_CONFIG["account_spam_delay"], 1
    )
    merged["account_spam_jitter_min"] = clamp_int(
        merged.get("account_spam_jitter_min"),
        DEFAULT_GLOBAL_CONFIG["account_spam_jitter_min"],
        0,
    )
    merged["account_spam_jitter_max"] = clamp_int(
        merged.get("account_spam_jitter_max"),
        DEFAULT_GLOBAL_CONFIG["account_spam_jitter_max"],
        0,
    )
    merged["account_spam_jitter_min"], merged["account_spam_jitter_max"] = normalize_jitter(
        merged["account_spam_jitter_min"], merged["account_spam_jitter_max"]
    )
    merged["check_depth"] = clamp_int(merged.get("check_depth"), 30, 1)

    merged["saved_pick_last_n"] = clamp_int(
        merged.get("saved_pick_last_n"),
        fallback=int(DEFAULT_GLOBAL_CONFIG.get("saved_pick_last_n", 3)),
        min_value=1,
    )
    merged["saved_pick_last_n"] = min(20, merged["saved_pick_last_n"])
    merged["saved_avoid_repeat"] = bool(merged.get("saved_avoid_repeat", True))

    # Drop legacy keys from older versions to avoid confusion.
    for key in (
        "text",
        "send_mode",
        "media_path",
        "media_caption",
        "punct_randomize_enabled",
        "punct_randomize_prob",
        "punct_randomize_min_changes",
        "source_channel_id",
        "source_channel_username",
        "source_channel_invite",
    ):
        merged.pop(key, None)

    return merged


async def safe_answer(cq: types.CallbackQuery, **kwargs) -> None:
    try:
        await cq.answer(**kwargs)
    except (TelegramBadRequest, TelegramNetworkError):
        pass


async def safe_edit(msg: types.Message, text: str, **kwargs) -> None:
    try:
        await msg.edit_text(text, **kwargs)
    except TelegramBadRequest:
        pass


API_ID, API_HASH, BOT_TOKEN, PHONE, ADMIN_ID, SESSION_FILE = require_runtime_config()

# Клиенты
client = TelegramClient(
    SESSION_FILE,
    api_id=API_ID,
    api_hash=API_HASH,
    system_version="5.13.1 x64",
)
storage = MemoryStorage()
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher(storage=storage)

# Данные
loaded_chats = load_json(CHATS_FILE, {})
if not isinstance(loaded_chats, dict):
    loaded_chats = {}

chats: dict[str, dict[str, Any]] = {
    str(chat_id): normalize_chat(cfg)
    for chat_id, cfg in loaded_chats.items()
}

loaded_global = load_json(GLOBAL_FILE, DEFAULT_GLOBAL_CONFIG)
global_config: dict[str, Any] = normalize_global(loaded_global)

save_json(CHATS_FILE, chats)
save_json(GLOBAL_FILE, global_config)

spam_tasks: dict[str, asyncio.Task] = {}
acc_spam_task: Optional[asyncio.Task] = None
pending_joins: dict[int, list[str]] = {}
notified_failures: set[tuple[str, str]] = set()
self_user_id: Optional[int] = None
last_saved_forwarded_by_chat: dict[str, int] = {}
send_locks_by_chat: dict[str, asyncio.Lock] = {}
client_start_lock = asyncio.Lock()


def get_send_lock(chat_id: str | int) -> asyncio.Lock:
    key = str(chat_id)
    lock = send_locks_by_chat.get(key)
    if lock is None:
        lock = asyncio.Lock()
        send_locks_by_chat[key] = lock
    return lock


async def ensure_client_started() -> None:
    async with client_start_lock:
        await client.start(PHONE)


async def get_self_user_id() -> int:
    global self_user_id
    if self_user_id is None:
        me = await client.get_me()
        self_user_id = int(me.id)
    return self_user_id


async def notify_admin_once(chat_id: str | int, reason: str) -> None:
    key = (str(chat_id), reason)
    if key in notified_failures:
        return

    notified_failures.add(key)
    try:
        await bot.send_message(ADMIN_ID, f"⚠️ Ошибка отправки в {chat_id}: {reason}")
    except Exception:
        pass


async def get_target_entity(target: str | int):
    value: str | int = target
    if isinstance(target, str):
        stripped = target.strip()
        if stripped.startswith("@"):
            value = stripped
        elif stripped.startswith("-100") and stripped[1:].isdigit():
            value = int(stripped)
        elif stripped.isdigit() or (stripped.startswith("-") and stripped[1:].isdigit()):
            value = int(stripped)

    return await client.get_entity(value)


async def forward_random_saved_message(target_chat_id: str | int) -> bool:
    """
    Пересылает случайное сообщение из последних N сообщений "Избранного" (Saved Messages).
    N берется из global_config["saved_pick_last_n"] (по умолчанию 3).
    """
    pick_n = clamp_int(global_config.get("saved_pick_last_n"), 3, 1)
    avoid_repeat = bool(global_config.get("saved_avoid_repeat", True))

    try:
        source_entity = await client.get_input_entity("me")
        source_messages = await client.get_messages(source_entity, limit=pick_n)
    except Exception as exc:
        await notify_admin_once(
            target_chat_id, f'не читается "Избранное": {type(exc).__name__}'
        )
        return False

    if not source_messages:
        await notify_admin_once(target_chat_id, 'в "Избранном" нет сообщений')
        return False

    # Telethon returns a list-like sequence of messages (newest first).
    candidates = [m for m in list(source_messages) if getattr(m, "id", None) is not None]
    if not candidates:
        await notify_admin_once(target_chat_id, 'в "Избранном" нет подходящих сообщений')
        return False

    chat_key = str(target_chat_id)
    last_id = last_saved_forwarded_by_chat.get(chat_key) if avoid_repeat else None
    if last_id is not None:
        filtered = [m for m in candidates if m.id != last_id]
        if filtered:
            candidates = filtered

    chosen = random.choice(candidates)

    try:
        target_entity = await get_target_entity(target_chat_id)
        await client.forward_messages(
            entity=target_entity,
            messages=chosen.id,
            from_peer=source_entity,
        )
        last_saved_forwarded_by_chat[chat_key] = int(chosen.id)
        return True
    except FloodWaitError as exc:
        await notify_admin_once(target_chat_id, f"FloodWaitError: wait {exc.seconds}s")
        await asyncio.sleep(int(getattr(exc, "seconds", 0)) or 1)
        return False
    except Exception as exc:
        await notify_admin_once(target_chat_id, f"{type(exc).__name__}: {exc}")
        return False


async def send_to_chat(chat_id: str | int) -> bool:
    async with get_send_lock(chat_id):
        return await forward_random_saved_message(chat_id)


async def spam_loop(chat_id: str) -> None:
    while chats.get(chat_id, {}).get("enabled", False):
        cfg = chats.get(chat_id, default_chat_config())
        await send_to_chat(chat_id)

        delay = with_jitter(
            base_delay=clamp_int(cfg.get("delay"), DEFAULT_CHAT_DELAY, 1),
            jitter_min=clamp_int(cfg.get("jitter_min"), DEFAULT_CHAT_JITTER_MIN, 0),
            jitter_max=clamp_int(cfg.get("jitter_max"), DEFAULT_CHAT_JITTER_MAX, 0),
        )
        await asyncio.sleep(delay)


def start_spam(chat_id: str) -> None:
    stop_spam(chat_id)
    spam_tasks[chat_id] = asyncio.create_task(spam_loop(chat_id))


def stop_spam(chat_id: str) -> None:
    task = spam_tasks.pop(chat_id, None)
    if task:
        task.cancel()


def restart_all() -> None:
    for cid, cfg in chats.items():
        if cfg.get("enabled"):
            start_spam(cid)
        else:
            stop_spam(cid)


async def account_spam_loop() -> None:
    await ensure_client_started()

    while global_config.get("account_spam_enabled", False):
        async for dialog in client.iter_dialogs():
            if getattr(dialog, "is_group", False) or getattr(dialog, "is_channel", False):
                await send_to_chat(dialog.id)
                await asyncio.sleep(1)

        delay = with_jitter(
            base_delay=clamp_int(global_config.get("account_spam_delay"), DEFAULT_CHAT_DELAY, 1),
            jitter_min=clamp_int(global_config.get("account_spam_jitter_min"), 60, 0),
            jitter_max=clamp_int(global_config.get("account_spam_jitter_max"), 180, 0),
        )
        await asyncio.sleep(delay)


def start_account_spam() -> None:
    global acc_spam_task
    stop_account_spam()
    acc_spam_task = asyncio.create_task(account_spam_loop())


def stop_account_spam() -> None:
    global acc_spam_task
    if acc_spam_task and not acc_spam_task.done():
        acc_spam_task.cancel()
    acc_spam_task = None


def saved_pick_label(n: int) -> str:
    if n == 1:
        return "Последнее"
    if n == 2:
        return "Рандом из 2"
    if n == 3:
        return "Рандом из 3"
    return f"Рандом из {n}"


def saved_pick_menu() -> types.InlineKeyboardMarkup:
    current = clamp_int(global_config.get("saved_pick_last_n"), 3, 1)

    def row(n: int, title: str) -> list[types.InlineKeyboardButton]:
        marker = " ✅" if current == n else ""
        return [types.InlineKeyboardButton(text=f"{title}{marker}", callback_data=f"saved_n:{n}")]

    return types.InlineKeyboardMarkup(
        inline_keyboard=[
            row(1, "Последнее"),
            row(2, "Рандомно из двух последних"),
            row(3, "Рандомно из трех последних"),
            [types.InlineKeyboardButton(text="Назад", callback_data="back_main")],
        ]
    )


def main_menu() -> types.InlineKeyboardMarkup:
    pick_n = clamp_int(global_config.get("saved_pick_last_n"), 3, 1)
    return types.InlineKeyboardMarkup(
        inline_keyboard=[
            [types.InlineKeyboardButton(text="Добавить чаты", callback_data="add_chats")],
            [
                types.InlineKeyboardButton(
                    text="Управление чатами", callback_data="manage_chats"
                )
            ],
            [
                types.InlineKeyboardButton(
                    text=f"Выбрать кол-во сообщений (сейчас: {saved_pick_label(pick_n)})",
                    callback_data="saved_pick_menu",
                )
            ],
            [types.InlineKeyboardButton(text="Проверка по чатам", callback_data="check_messages")],
            [
                types.InlineKeyboardButton(
                    text="Включить спам по чатам на аккаунте",
                    callback_data="acc_spam_on",
                )
            ],
            [
                types.InlineKeyboardButton(
                    text="Выключить спам по чатам на аккаунте",
                    callback_data="acc_spam_off",
                )
            ],
            [types.InlineKeyboardButton(text="Включить все", callback_data="enable_all")],
            [types.InlineKeyboardButton(text="Отключить все", callback_data="disable_all")],
        ]
    )


def chats_menu() -> types.InlineKeyboardMarkup:
    rows: list[list[types.InlineKeyboardButton]] = []
    for chat_id, cfg in chats.items():
        marker = "✅" if cfg.get("enabled") else "❌"
        rows.append(
            [
                types.InlineKeyboardButton(
                    text=f"{chat_id} [{marker}]",
                    callback_data=f"chat:{chat_id}",
                )
            ]
        )

    rows.append([types.InlineKeyboardButton(text="Назад", callback_data="back_main")])
    return types.InlineKeyboardMarkup(inline_keyboard=rows)


def chat_actions_menu(chat_id: str) -> types.InlineKeyboardMarkup:
    cfg = chats[chat_id]
    enabled_text = "Включить" if not cfg.get("enabled") else "Отключить"
    delay = cfg.get("delay", DEFAULT_CHAT_DELAY)
    jmin = cfg.get("jitter_min", DEFAULT_CHAT_JITTER_MIN)
    jmax = cfg.get("jitter_max", DEFAULT_CHAT_JITTER_MAX)

    return types.InlineKeyboardMarkup(
        inline_keyboard=[
            [
                types.InlineKeyboardButton(
                    text=enabled_text,
                    callback_data=f"toggle:{chat_id}",
                )
            ],
            [
                types.InlineKeyboardButton(
                    text=f"Задержка: {delay}s (+{jmin}..+{jmax}s)",
                    callback_data=f"delay:{chat_id}",
                )
            ],
            [
                types.InlineKeyboardButton(
                    text="Удалить чат",
                    callback_data=f"delete:{chat_id}",
                )
            ],
            [types.InlineKeyboardButton(text="Назад", callback_data="manage_chats")],
        ]
    )


@dp.message(Command("start"))
async def cmd_start(msg: types.Message) -> None:
    if not is_admin(msg.from_user.id):
        return

    try:
        me = await bot.get_me()
        logging.info("Bot OK: @%s (id=%s)", me.username, me.id)
    except TelegramUnauthorizedError:
        await msg.answer("❌ Невалидный BOT_TOKEN. Проверьте токен в ENV/коде.")
        return

    await msg.answer("Главное меню:", reply_markup=main_menu())


@dp.callback_query(lambda c: c.data == "back_main")
async def cb_back_main(cq: types.CallbackQuery) -> None:
    if not is_admin(cq.from_user.id):
        return await safe_answer(cq)

    await safe_edit(cq.message, "Главное меню:", reply_markup=main_menu())
    await safe_answer(cq)


@dp.callback_query(lambda c: c.data == "manage_chats")
async def cb_manage_chats(cq: types.CallbackQuery) -> None:
    if not is_admin(cq.from_user.id):
        return await safe_answer(cq)

    await safe_edit(cq.message, "Список чатов:", reply_markup=chats_menu())
    await safe_answer(cq)


@dp.callback_query(lambda c: c.data == "saved_pick_menu")
async def cb_saved_pick_menu(cq: types.CallbackQuery) -> None:
    if not is_admin(cq.from_user.id):
        return await safe_answer(cq)

    await safe_edit(
        cq.message,
        "Выберите кол-во последних сообщений из «Избранного», из которых будет выбираться пересылка:",
        reply_markup=saved_pick_menu(),
    )
    await safe_answer(cq)


@dp.callback_query(lambda c: c.data.startswith("saved_n:"))
async def cb_saved_pick_n(cq: types.CallbackQuery) -> None:
    if not is_admin(cq.from_user.id):
        return await safe_answer(cq)

    raw = (cq.data or "").split(":", 1)[1] if ":" in (cq.data or "") else ""
    n = clamp_int(raw, fallback=3, min_value=1)
    n = min(20, n)
    global_config["saved_pick_last_n"] = n
    save_json(GLOBAL_FILE, global_config)

    await safe_edit(cq.message, "Главное меню:", reply_markup=main_menu())
    await safe_answer(cq, text=f"Установлено: {saved_pick_label(n)}")


@dp.callback_query(lambda c: c.data == "add_chats")
async def cb_add_chats(cq: types.CallbackQuery, state: FSMContext) -> None:
    if not is_admin(cq.from_user.id):
        return await safe_answer(cq, text="Доступ запрещен.", show_alert=True)

    await safe_edit(cq.message, "Отправьте список чатов (ID, @username или ссылки t.me/...):")
    await state.set_state(States.awaiting_chat_ids)
    await safe_answer(cq)


@dp.callback_query(lambda c: c.data == "acc_spam_on")
async def cb_acc_spam_on(cq: types.CallbackQuery) -> None:
    if not is_admin(cq.from_user.id):
        return await safe_answer(cq, text="Доступ запрещен.", show_alert=True)

    global_config["account_spam_enabled"] = True
    save_json(GLOBAL_FILE, global_config)
    start_account_spam()
    await cq.message.answer("✅ Спам по чатам аккаунта включен.")
    await safe_answer(cq, text="Включено")


@dp.callback_query(lambda c: c.data == "acc_spam_off")
async def cb_acc_spam_off(cq: types.CallbackQuery) -> None:
    if not is_admin(cq.from_user.id):
        return await safe_answer(cq, text="Доступ запрещен.", show_alert=True)

    global_config["account_spam_enabled"] = False
    save_json(GLOBAL_FILE, global_config)
    stop_account_spam()
    await cq.message.answer("⏹ Спам по чатам аккаунта выключен.")
    await safe_answer(cq, text="Выключено")


@dp.callback_query(lambda c: c.data == "join_chats")
async def cb_join_chats(cq: types.CallbackQuery) -> None:
    if not is_admin(cq.from_user.id):
        return await safe_answer(cq)

    await safe_answer(cq, text="Начинаю вступление...")

    items = pending_joins.pop(cq.from_user.id, [])
    if not items:
        await cq.message.answer("⚠️ Нет списка чатов для вступления в текущей сессии.")
        return

    report: list[str] = []
    await ensure_client_started()

    for raw_item in items:
        item = raw_item.strip()
        if not item:
            continue

        try:
            if item.lower().startswith(("http://", "https://")):
                parsed = urlparse(item)
                path = (parsed.path or "").lstrip("/")
                if not path:
                    raise ValueError("EmptyLinkPath")

                if path.startswith("+"):
                    invite_code = path[1:]
                    await client(ImportChatInviteRequest(invite_code))
                elif path.startswith("joinchat/"):
                    invite_code = path.split("/", 1)[1]
                    await client(ImportChatInviteRequest(invite_code))
                else:
                    username = path.split("/", 1)[0]
                    await client(JoinChannelRequest(username))
            else:
                username_or_id = item[1:] if item.startswith("@") else item
                await client(JoinChannelRequest(username_or_id))

            report.append(f"{item}: ✅")
        except (RPCError, ValueError) as exc:
            report.append(f"{item}: ❌ {type(exc).__name__}")
        except Exception as exc:
            report.append(f"{item}: ❌ {type(exc).__name__}")

    text = "Отчет о вступлениях:\n" + "\n".join(report)
    await cq.message.answer(text)


@dp.callback_query(lambda c: c.data.startswith("chat:"))
async def cb_chat(cq: types.CallbackQuery) -> None:
    if not is_admin(cq.from_user.id):
        return await safe_answer(cq)

    chat_id = cq.data.split(":", 1)[1]
    if chat_id not in chats:
        await safe_answer(cq, text="Чат не найден", show_alert=True)
        return

    await safe_edit(cq.message, f"Настройки {chat_id}:", reply_markup=chat_actions_menu(chat_id))
    await safe_answer(cq)


@dp.callback_query(lambda c: c.data.startswith("toggle:"))
async def cb_toggle(cq: types.CallbackQuery) -> None:
    if not is_admin(cq.from_user.id):
        return await safe_answer(cq)

    chat_id = cq.data.split(":", 1)[1]
    if chat_id not in chats:
        await safe_answer(cq, text="Чат не найден", show_alert=True)
        return

    chats[chat_id]["enabled"] = not chats[chat_id].get("enabled", False)
    save_json(CHATS_FILE, chats)

    if chats[chat_id]["enabled"]:
        start_spam(chat_id)
    else:
        stop_spam(chat_id)

    await safe_answer(cq, text="Статус изменен")
    await cb_manage_chats(cq)


@dp.callback_query(lambda c: c.data.startswith("delay:"))
async def cb_delay(cq: types.CallbackQuery, state: FSMContext) -> None:
    if not is_admin(cq.from_user.id):
        return await safe_answer(cq)

    chat_id = cq.data.split(":", 1)[1]
    if chat_id not in chats:
        await safe_answer(cq, text="Чат не найден", show_alert=True)
        return

    await cq.message.answer(
        "Введите задержку:\n"
        "1) Только база в секундах: 21600\n"
        "2) База и диапазон добавки: 21600 60 180"
    )
    await state.update_data(chat_id=chat_id)
    await state.set_state(States.awaiting_delay)
    await safe_answer(cq)


@dp.callback_query(lambda c: c.data.startswith("delete:"))
async def cb_delete(cq: types.CallbackQuery) -> None:
    if not is_admin(cq.from_user.id):
        return await safe_answer(cq)

    chat_id = cq.data.split(":", 1)[1]
    chats.pop(chat_id, None)
    save_json(CHATS_FILE, chats)
    stop_spam(chat_id)

    await safe_answer(cq, text="Чат удален")
    await cb_manage_chats(cq)


@dp.callback_query(lambda c: c.data == "enable_all")
async def cb_enable_all(cq: types.CallbackQuery) -> None:
    if not is_admin(cq.from_user.id):
        return await safe_answer(cq)

    for cfg in chats.values():
        cfg["enabled"] = True
    save_json(CHATS_FILE, chats)

    restart_all()
    await safe_edit(cq.message, "Главное меню:", reply_markup=main_menu())
    await safe_answer(cq, text="Все чаты включены")


@dp.callback_query(lambda c: c.data == "disable_all")
async def cb_disable_all(cq: types.CallbackQuery) -> None:
    if not is_admin(cq.from_user.id):
        return await safe_answer(cq)

    for cfg in chats.values():
        cfg["enabled"] = False
    save_json(CHATS_FILE, chats)

    restart_all()
    await safe_edit(cq.message, "Главное меню:", reply_markup=main_menu())
    await safe_answer(cq, text="Все чаты отключены")


async def chat_contains_our_message(chat_id: str, depth: int) -> bool:
    try:
        entity = await get_target_entity(chat_id)
        me_id = await get_self_user_id()
    except Exception:
        return False

    async for msg in client.iter_messages(entity, limit=depth):
        if msg.sender_id != me_id:
            continue
        return True
    return False


async def run_delivery_check() -> tuple[list[str], list[str]]:
    failed: list[str] = []
    passed: list[str] = []

    depth = clamp_int(global_config.get("check_depth"), 30, 1)

    for chat_id in chats.keys():
        ok = await chat_contains_our_message(
            chat_id=chat_id,
            depth=depth,
        )
        (passed if ok else failed).append(chat_id)

    return failed, passed


async def send_failed_list(msg: types.Message, failed: list[str], passed: list[str]) -> None:
    if not failed:
        await msg.answer(f"✅ Проверка: все чаты прошли ({len(passed)} из {len(chats)}).")
        return

    text = (
        f"⚠️ Проверка завершена. Не прошли: {len(failed)} из {len(chats)}\n"
        "Список:\n"
        + "\n".join(f"- {c}" for c in failed)
    )
    # На всякий случай режем на куски.
    for i in range(0, len(text), 3500):
        await msg.answer(text[i : i + 3500])


@dp.callback_query(lambda c: c.data == "check_messages")
async def cb_check_messages(cq: types.CallbackQuery) -> None:
    if not is_admin(cq.from_user.id):
        return await safe_answer(cq)

    await safe_answer(cq, text="Проверяю...")
    failed, passed = await run_delivery_check()
    await send_failed_list(cq.message, failed, passed)


@dp.message()
async def handle_states(message: types.Message, state: FSMContext) -> None:
    if not is_admin(message.from_user.id):
        return

    current_state = await state.get_state()

    if current_state == States.awaiting_chat_ids.state:
        chat_ids = [item.strip() for item in (message.text or "").replace("\n", " ").split() if item.strip()]

        if not chat_ids:
            await message.answer("⚠️ Список пуст. Отправьте хотя бы один чат.")
            return

        for chat_id in chat_ids:
            existing = chats.get(chat_id)
            chats[chat_id] = normalize_chat(existing)

        save_json(CHATS_FILE, chats)
        pending_joins[message.from_user.id] = chat_ids

        keyboard = types.InlineKeyboardMarkup(
            inline_keyboard=[
                [types.InlineKeyboardButton(text="Вступать в чаты", callback_data="join_chats")],
                [types.InlineKeyboardButton(text="Назад", callback_data="back_main")],
            ]
        )
        await message.answer("Чаты добавлены.", reply_markup=keyboard)
        await state.clear()
        return

    if current_state == States.awaiting_delay.state:
        data = await state.get_data()
        chat_id = data.get("chat_id")

        if not chat_id or chat_id not in chats:
            await message.answer("⚠️ Чат не найден.")
            await state.clear()
            return

        try:
            delay, jitter_min, jitter_max = parse_delay_input(message.text or "", chats[chat_id])
            chats[chat_id]["delay"] = delay
            chats[chat_id]["jitter_min"] = jitter_min
            chats[chat_id]["jitter_max"] = jitter_max
            save_json(CHATS_FILE, chats)

            if chats[chat_id].get("enabled"):
                start_spam(chat_id)

            await message.answer(
                f"✅ Задержка для {chat_id}: {delay}s + случайно {jitter_min}..{jitter_max}s"
            )
        except ValueError:
            await message.answer(
                "❌ Неверный формат. Используйте:\n"
                "1200\n"
                "или\n"
                "1200 60 180"
            )

        await state.clear()
        await message.answer(
            f"Настройки {chat_id}:",
            reply_markup=chat_actions_menu(chat_id),
        )
        return


async def main() -> None:
    await ensure_client_started()

    try:
        me = await bot.get_me()
        logging.info("Bot OK: @%s (id=%s)", me.username, me.id)
    except TelegramUnauthorizedError:
        logging.error("BOT_TOKEN невалиден/отозван. Проверьте токен.")
        return

    restart_all()
    if global_config.get("account_spam_enabled"):
        start_account_spam()

    try:
        await dp.start_polling(bot, skip_updates=True)
    finally:
        stop_account_spam()
        for task in list(spam_tasks.values()):
            task.cancel()
        await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
