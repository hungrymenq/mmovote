"""Состояние одного сообщения ручного запуска голосования."""
import asyncio
import json
import logging
from collections import Counter
from uuid import uuid4

from pyrogram.errors import MessageIdInvalid, MessageNotModified
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from db.models import get_db, set_setting

logger = logging.getLogger("mmovote.manual_vote")
KEY_PREFIX = "manual_vote_status:"
EDIT_TIMEOUT = 6
_instance_id = uuid4().hex


def _status_key(chat_id, message_id):
    return f"{KEY_PREFIX}{chat_id}:{message_id}"


def remember_start(chat_id, message_id, total):
    key = _status_key(chat_id, message_id)
    set_setting(key, json.dumps({"total": total, "owner": _instance_id}))


async def update_status(client, chat_id, message_id, text, *, running=False):
    controls = [[InlineKeyboardButton("📊 Админ-панель", callback_data="admin_panel")]]
    if running:
        controls.insert(0, [InlineKeyboardButton("⏹ Остановить", callback_data="stop_voting")])
    try:
        await asyncio.wait_for(
            client.edit_message_text(chat_id, message_id, text, reply_markup=InlineKeyboardMarkup(controls)),
            timeout=EDIT_TIMEOUT,
        )
        return True
    except (MessageIdInvalid, MessageNotModified):
        return True
    except Exception as error:
        logger.warning("Не удалось обновить сообщение ручного запуска (%s)", type(error).__name__)
        return False


async def finish_status(client, chat_id, message_id, text):
    key = _status_key(chat_id, message_id)
    set_setting(key, json.dumps({"text": text}, ensure_ascii=False))
    if await update_status(client, chat_id, message_id, text):
        with get_db() as conn:
            conn.execute("DELETE FROM settings WHERE key=?", (key,))


async def restore_statuses(client):
    """Закрывает сообщения прерванных запусков и доставляет сохранённые итоги."""
    rows = get_db().execute("SELECT key,value FROM settings WHERE key GLOB ? LIMIT 20",
                            (f"{KEY_PREFIX}*",)).fetchall()
    for row in rows:
        try:
            chat_id, message_id = map(int, row["key"].removeprefix(KEY_PREFIX).split(":"))
            status = json.loads(row["value"])
            if status.get("owner") == _instance_id:
                continue
            text = status.get("text") or (
                f"⏹ Ручной запуск прерван перезапуском.\n"
                f"Аккаунтов в запуске: {status['total']}\n"
                "Результаты отправок доступны в общем списке за день."
            )
            await finish_status(client, chat_id, message_id, text)
        except (ValueError, TypeError, KeyError):
            logger.warning("Не удалось прочитать сохранённый статус ручного запуска")


def render_result(total, results, *, cancelled=False):
    counts = Counter()
    for result in results:
        if result.get("cancelled"):
            counts["cancelled"] += 1
        elif result.get("already_voted") or result.get("confirmed"):
            counts["already"] += 1
        elif result.get("skipped") or result.get("deferred"):
            counts["deferred"] += 1
        elif result.get("uncertain"):
            counts["uncertain"] += 1
        elif result.get("success"):
            counts["sent"] += 1
        else:
            counts["failed"] += 1
    if cancelled or counts["cancelled"]:
        title = "⏹ Ручной запуск остановлен"
    else:
        title = "🏁 Ручной запуск завершён"
    lines = [title, f"Аккаунтов: {total}", f"Отправлено на сверку: {counts['sent']}"]
    for key, label in (
        ("already", "Уже голосовали"), ("uncertain", "Ответ не получен, ждут сверки"),
        ("deferred", "Отложено или пропущено"), ("cancelled", "Остановлено"),
        ("failed", "Ошибок"),
    ):
        if counts[key]:
            lines.append(f"{label}: {counts[key]}")
    return "\n".join(lines)
