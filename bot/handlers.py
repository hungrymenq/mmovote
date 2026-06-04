"""
Telegram Bot — MMOVote control interface
Admin panel + user personal accounts + alert system
"""
import asyncio
import logging
import os
import random
import subprocess
import sys
import time
from datetime import datetime
from typing import Optional

from pyrogram import Client, filters
from pyrogram.types import (
    Message, InlineKeyboardButton, InlineKeyboardMarkup,
    CallbackQuery
)
from pyrogram.enums import ParseMode

import config
from db.models import (
    init_db, get_user, add_user, is_admin,
    get_all_accounts, get_active_accounts, add_account,
    delete_account, get_today_stats, get_weekly_report,
    add_proxy as db_add_proxy, get_proxies,
    delete_failed_proxies, delete_all_proxies,
    get_recent_logs,
    set_setting, get_setting, add_log,
    get_account,
    get_unconfirmed_votes, confirm_vote,
    check_trial_abuse, is_value_active_elsewhere, get_user_limit,
    get_user_accounts_count, update_user_subscription, ban_user,
    get_now, save_vote_result,
)
from engine.voter import VoteEngine
from utils.proxy import parse_proxy, get_proxy_formats_help, check_proxy, update_proxy_status, assign_proxy_to_account, import_proxies_from_text

logger = logging.getLogger("mmovote.bot")

# Patch CallbackQuery.answer to globally prevent crashes if queries expire or are already answered
# and patch Message.edit_text / Client.edit_message_text to ignore MessageNotModified errors
try:
    from pyrogram.errors import QueryIdInvalid, MessageNotModified
    from pyrogram.types import Message
    from pyrogram import Client
    
    _original_callback_answer = CallbackQuery.answer
    async def _safe_callback_answer(self, *args, **kwargs):
        try:
            return await _original_callback_answer(self, *args, **kwargs)
        except QueryIdInvalid:
            pass  # Query already answered or expired
        except Exception as e:
            logger.warning(f"Failed to answer callback query: {e}")
    CallbackQuery.answer = _safe_callback_answer

    _original_edit_text = Message.edit_text
    async def _safe_edit_text(self, *args, **kwargs):
        try:
            return await _original_edit_text(self, *args, **kwargs)
        except MessageNotModified:
            return self
    Message.edit_text = _safe_edit_text

    _original_client_edit_text = Client.edit_message_text
    async def _safe_client_edit_text(self, *args, **kwargs):
        try:
            return await _original_client_edit_text(self, *args, **kwargs)
        except MessageNotModified:
            return True
    Client.edit_message_text = _safe_client_edit_text

except Exception as patch_err:
    logger.error(f"Failed to patch Pyrogram methods: {patch_err}")

voting_in_progress = False
voting_results = []
voting_lock = asyncio.Lock()

def create_app() -> Client:
    """Create and return the Pyrogram bot client"""
    token = config.BOT_TOKEN or os.getenv("BOT_TOKEN", "")
    if not token:
        raise ValueError("BOT_TOKEN is empty! Check .env file")
    # api_id/api_hash from Telegram for bot usage
    # These are required by Pyrogram for session creation
    app = Client(
        "mmovote_bot",
        bot_token=token.strip(),
        api_id=config.API_ID,
        api_hash=config.API_HASH,
        workdir=".",
        in_memory=False,
    )
    return app


async def is_admin_user(tg_id: int) -> bool:
    if tg_id in config.ADMIN_IDS:
        return True
    user = get_user(tg_id)
    return user and user.get("is_admin") == 1


# ─── HELPERS ───

def make_account_text(acc: dict) -> str:
    """Format a single account for display"""
    status_emoji = {"active": "✅", "error": "❌", "banned": "🚫"}.get(acc["status"], "❓")
    last_vote = acc["last_vote"][:16] if acc["last_vote"] else "никогда"
    return (
        f"{status_emoji} `{acc['email']}`\n"
        f"   Ник: `{acc['nickname'] or 'не указан'}`\n"
        f"   Голосов: `{acc['votes_total']}` | Последний: `{last_vote}`\n"
        f"   Статус: `{acc['status']}`\n"
    )


async def notify_admin(client: Client, text: str):
    """Send notification to all admins"""
    for admin_id in config.ADMIN_IDS:
        try:
            await client.send_message(admin_id, text, parse_mode=ParseMode.MARKDOWN)
        except Exception as e:
            logger.error(f"Failed to notify admin {admin_id}: {e}")


def build_start_text(is_admin: bool, trial_days: int = 7, account_limit: int = 3) -> str:
    if is_admin:
        return (
            "🤖 **MMOVote Bot** — панель управления\n\n"
            "🛡 Роль: `Администратор`\n\n"
            "Управляйте пользователями, аккаунтами, прокси, расписанием и проверкой голосов через кнопки ниже."
        )

    return (
        "🤖 **MMOVote Bot**\n\n"
        "Бот помогает ежедневно голосовать на **all.mmotop.ru** и отслеживать результат по каждому аккаунту.\n\n"
        f"🎁 Пробный период: **{trial_days} дней**. Лимит аккаунтов: **{account_limit}**.\n\n"
        "**Что доступно в личном кабинете:**\n"
        "• добавление и редактирование аккаунтов MMOTOP;\n"
        "• личные прокси и общая проверка прокси;\n"
        "• ручной запуск и ежедневное автоголосование;\n"
        "• история, статусы, скриншоты и проверка подтверждения;\n"
        "• подписка и увеличение количества слотов.\n\n"
        "Откройте **Личный кабинет**, чтобы настроить аккаунты и проверить текущий статус."
    )


def build_admin_contact_url() -> str:
    if config.ADMIN_CONTACT_URL:
        return config.ADMIN_CONTACT_URL
    if config.ADMIN_IDS:
        return f"tg://user?id={config.ADMIN_IDS[0]}"
    return "https://t.me/"


def build_admin_contact_keyboard(back_callback: str = "user_subscription") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("Связаться с админом", url=build_admin_contact_url())],
        [InlineKeyboardButton("← Назад", callback_data=back_callback)],
    ])


def build_payment_contact_text(details_text: str) -> str:
    return (
        "📥 **Активация подписки**\n\n"
        f"Вы выбрали: **{details_text}**\n\n"
        "Свяжитесь с администратором по кнопке ниже, договоритесь об оплате и передайте игровые данные напрямую.\n\n"
        "После оплаты администратор сам активирует подписку в панели управления. Отправлять подтверждение в бота не нужно."
    )


_ADMIN_PENDING_KEYS = (
    "waiting_admin_search_user",
    "waiting_admin_add_account",
    "waiting_admin_setlimit_user",
    "edit_vote_time_pending",
    "delete_account_pending",
    "edit_account_pending",
    "assign_proxy_pending",
)


def _pending_key(name: str, user_id: int) -> str:
    return f"{name}_{user_id}"


def set_pending_state(name: str, user_id: int, value: str) -> None:
    set_setting(_pending_key(name, user_id), value)
    set_setting(name, "")


def get_pending_state(name: str, user_id: int) -> str:
    return get_setting(_pending_key(name, user_id), "") or get_setting(name, "")


def clear_pending_state(name: str, user_id: int) -> None:
    set_setting(_pending_key(name, user_id), "")
    set_setting(name, "")


def clear_user_navigation_state(user_id: int) -> None:
    for key in _ADMIN_PENDING_KEYS:
        set_setting(_pending_key(key, user_id), "")
    set_setting(f"edit_user_{user_id}", "")
    set_setting(f"alert_{user_id}", "")
    set_setting(f"waiting_receipt_{user_id}", "")


def build_payment_details_from_plan(plan: str) -> str:
    if plan.startswith("slots_"):
        try:
            slots = int(plan.split("_")[1])
        except Exception:
            slots = 1
        price = 300 + (slots - 1) * 50
        return f"Подписка на {slots} слотов за {price} голды"
    return f"Тариф {plan.upper()}"


# ─── COMMANDS ───

async def cmd_start(client: Client, message: Message, edit: bool = False):
    user_id = message.from_user.id if message.from_user else message.chat.id
    first_name = message.from_user.first_name if (message.from_user and message.from_user.first_name) else ""
    
    # Check if user already exists
    existing_user = get_user(user_id)
    
    if not existing_user:
        # Give everyone the 7-day trial automatically
        add_user(user_id, first_name or f"User_{user_id}", trial_days=7)
    else:
        # User exists, but update nickname if it was blank
        if not existing_user.get("nickname"):
            add_user(user_id, first_name or f"User_{user_id}")
            
    is_adm = await is_admin_user(user_id)

    if is_adm:
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("📊 Админ-панель", callback_data="admin_panel")],
            [InlineKeyboardButton("👤 Личный кабинет", callback_data="user_cabinet")],
        ])
        text = build_start_text(is_admin=True)
    else:
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("👤 Личный кабинет", callback_data="user_cabinet")],
        ])
        text = build_start_text(is_admin=False)

    if edit:
        try:
            await message.edit_text(
                text,
                reply_markup=keyboard,
                parse_mode=ParseMode.MARKDOWN,
                disable_web_page_preview=True
            )
            return
        except Exception as e:
            logger.warning(f"Failed to edit start message: {e}")

    await message.reply(
        text,
        reply_markup=keyboard,
        parse_mode=ParseMode.MARKDOWN,
        disable_web_page_preview=True
    )


async def cmd_admin(client: Client, message: Message):
    if not await is_admin_user(message.from_user.id):
        await message.reply("⛔ Нет доступа.")
        return

    stats = get_today_stats()
    global voting_in_progress

    text = (
        f"⚡ **Панель Администратора MMOVote**\n\n"
        f"📈 **Статистика системы:**\n"
        f"├ 👥 Всего аккаунтов: `{stats['total']}` (Активно: `{stats['active']}`)\n"
        f"├ 🗳 Успешных голосов сегодня: `{stats['votes_today']}`\n"
        f"├ 🔁 Попыток сегодня: `{stats.get('attempts_today', stats['votes_today'])}`\n"
        f"├ ℹ️ Уже голосовал: `{stats.get('already_voted', 0)}`\n"
        f"├ ✔️ Подтверждено голосов: `{stats['confirmed']}`\n"
        f"└ ❌ Ошибок сегодня: `{stats['errors']}`\n\n"
        f"⚙️ **Режим работы:**\n"
        f"└ 🚦 Статус: {'🔴 Идёт голосование...' if voting_in_progress else '🟢 В режиме ожидания'}"
    )

    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("▶ Запустить" if not voting_in_progress else "⏹ Остановить",
                              callback_data="start_voting" if not voting_in_progress else "stop_voting")],
        [InlineKeyboardButton("👥 Пользователи", callback_data="admin_users"),
         InlineKeyboardButton("📋 Аккаунты", callback_data="admin_accounts"),
         InlineKeyboardButton("🔌 Прокси", callback_data="admin_proxies")],
        [InlineKeyboardButton("📊 Отчет", callback_data="weekly_report"),
         InlineKeyboardButton("📝 Логи", callback_data="show_logs")],
        [InlineKeyboardButton("➕ Добавить аккаунт", callback_data="add_account"),
         InlineKeyboardButton("➕ Добавить прокси", callback_data="add_proxy")],
        [InlineKeyboardButton("🔄 Обновить бота", callback_data="update_bot")],
        [InlineKeyboardButton("◀ Назад в меню", callback_data="back_main")],
    ])

    await message.reply(text, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)


async def cmd_me(client: Client, message: Message):
    """Show user cabinet via text command /me"""
    user_id = message.from_user.id
    add_user(user_id, message.from_user.first_name or "")
    text, keyboard = await get_user_cabinet_data(user_id)
    await message.reply(text[:4000], reply_markup=keyboard,
                        parse_mode=ParseMode.MARKDOWN)


async def cmd_link_account(client: Client, message: Message):
    """Instructions to link account via text command /link_account"""
    user_id = message.from_user.id
    add_user(user_id, message.from_user.first_name or "")
    text = (
        "➕ **Добавление нового аккаунта MMOTOP**\n\n"
        "Отправьте мне сообщение в формате:\n"
        "`почта_mmotop:пароль_mmotop:ЛОГИН_ИЗ_ИГРЫ`\n\n"
        "**Где:**\n"
        "• `почта_mmotop` — почта от вашего аккаунта MMOTOP\n"
        "• `пароль_mmotop` — пароль от вашего аккаунта MMOTOP\n"
        "• `ЛОГИН_ИЗ_ИГРЫ` — имя вашего персонажа (игровой ник), за которого бот будет голосовать\n\n"
        "**Пример:**\n"
        "`saneagordon@gmail.com:mypass123:hungryy`"
    )
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("◀ В личный кабинет", callback_data="user_cabinet")
    ]])
    await message.reply(text, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)


async def cmd_my_votes(client: Client, message: Message):
    """Show last 10 votes for user's accounts via text command /my_votes"""
    user_id = message.from_user.id
    add_user(user_id, message.from_user.first_name or "")
    accounts = [a for a in get_all_accounts() if a.get("owner_tg_id") == user_id]

    if not accounts:
        await message.reply(
            "❌ **У вас нет привязанных аккаунтов.**\n"
            "Сначала добавьте аккаунт в 👤 Личном кабинете.",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("👤 В личный кабинет", callback_data="user_cabinet")
            ]]),
            parse_mode=ParseMode.MARKDOWN
        )
        return

    from db.models import get_db
    conn = get_db()
    acc_ids = [a["id"] for a in accounts]
    placeholders = ",".join("?" for _ in acc_ids)
    
    rows = conn.execute(
        f"SELECT v.*, a.email, a.nickname FROM votes v "
        f"JOIN accounts a ON v.account_id = a.id "
        f"WHERE v.account_id IN ({placeholders}) "
        f"ORDER BY v.voted_at DESC LIMIT 10",
        acc_ids
    ).fetchall()

    text = "📋 **История ваших голосов (последние 10):**\n\n"
    if not rows:
        text += "История голосов пуста. Бот еще не совершал голосований для ваших аккаунтов."
    else:
        for r in rows:
            voted_time = r["voted_at"][:16].replace("T", " ")
            status = "✅ Засчитан" if r["confirmed"] else (f"❌ Ошибка ({r['error'][:30]})" if r["error"] else "⏳ Ожидает проверки")
            text += (
                f"👤 `{r['nickname'] or r['email']}`\n"
                f"   📅 `{voted_time}` — {status}\n\n"
            )

    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("◀ В личный кабинет", callback_data="user_cabinet")
    ]])
    await message.reply(text[:4000], reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)


async def user_votes_history_cb(client: Client, callback: CallbackQuery):
    """Show last 10 votes for user (callback version of /my_votes)."""
    user_id = callback.from_user.id
    add_user(user_id, callback.from_user.first_name or "")
    accounts = [a for a in get_all_accounts() if a.get("owner_tg_id") == user_id]
    if not accounts:
        await callback.answer("У вас нет привязанных аккаунтов", show_alert=True)
        return
    from db.models import get_db
    conn = get_db()
    acc_ids = [a["id"] for a in accounts]
    placeholders = ",".join("?" for _ in acc_ids)
    rows = conn.execute(
        f"SELECT v.*, a.email, a.nickname FROM votes v JOIN accounts a ON v.account_id = a.id WHERE v.account_id IN ({placeholders}) ORDER BY v.voted_at DESC LIMIT 10",
        acc_ids
    ).fetchall()
    text = "📋 История ваших голосов (последние 10):\n\n"
    if not rows:
        text += "История голосов пуста."
    else:
        for r in rows:
            voted_time = r["voted_at"][:16].replace("T", " ")
            if r["confirmed"]:
                status = "✅ Засчитан"
            elif r["error"]:
                status = f"❌ Ошибка ({r['error'][:30]})"
            else:
                status = "⏳ Ожидает проверки"
            text += f"👤 {r['nickname'] or r['email']}\n   📅 {voted_time} — {status}\n\n"
    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("◀ В личный кабинет", callback_data="user_cabinet")]])
    try:
        await callback.message.edit_text(text[:4000], reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)
    except Exception:
        await callback.message.reply(text[:4000], reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)
    await callback.answer()


async def cmd_proof(client: Client, message: Message):
    """Command to get the last vote screenshot for user's accounts"""
    user_id = message.from_user.id
    add_user(user_id, message.from_user.first_name or "")
    accounts = [a for a in get_all_accounts() if a.get("owner_tg_id") == user_id]
    
    if not accounts:
        await message.reply(
            "❌ **У вас нет привязанных аккаунтов.**\n"
            "Сначала добавьте аккаунт в 👤 Личном кабинете.",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("👤 В личный кабинет", callback_data="user_cabinet")
            ]]),
            parse_mode=ParseMode.MARKDOWN
        )
        return

    from db.models import get_db
    import os
    conn = get_db()
    acc_ids = [a["id"] for a in accounts]
    placeholders = ",".join("?" for _ in acc_ids)
    
    row = conn.execute(
        f"SELECT v.*, a.email, a.nickname FROM votes v "
        f"JOIN accounts a ON v.account_id = a.id "
        f"WHERE v.account_id IN ({placeholders}) AND v.screenshot_path IS NOT NULL AND v.screenshot_path != '' "
        f"ORDER BY v.voted_at DESC LIMIT 1",
        acc_ids
    ).fetchone()
    
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("◀ В личный кабинет", callback_data="user_cabinet")
    ]])
    
    if row and row["screenshot_path"] and os.path.exists(row["screenshot_path"]):
        await client.send_photo(
            user_id,
            photo=row["screenshot_path"],
            caption=(
                f"📸 **Последний скриншот голосования**\n\n"
                f"👤 Аккаунт: `{row['email']}`\n"
                f"🎮 Ник: `{row['nickname']}`\n"
                f"📅 Дата голосования: `{row['voted_at'][:16].replace('T', ' ')}`"
            ),
            reply_markup=keyboard,
            parse_mode=ParseMode.MARKDOWN
        )
    else:
        await message.reply(
            "📸 **Последний скриншот не найден**\n\n"
            "Похоже, вы еще не голосовали через бота или скриншоты были удалены.\n"
            "Вы можете запросить скриншот вручную через Личный кабинет.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("📸 Сделать скриншот сейчас", callback_data="request_screenshot")],
                [InlineKeyboardButton("◀ В личный кабинет", callback_data="user_cabinet")]
            ]),
            parse_mode=ParseMode.MARKDOWN
        )


# Admin User Management callbacks
async def handle_admin_approve_payment(client: Client, callback: CallbackQuery):
    parts = callback.data.split("_")
    # Format: adm_app_slots_{slots}_{user_id} or adm_app_{plan}_{user_id}
    if parts[2] == "slots":
        slots = int(parts[3])
        user_id = int(parts[4])
        # Update plan to 'paid', 30 days, custom slot limit
        update_user_subscription(user_id, "paid", 30, limit=slots)
        plan_display = f"Оплаченный ({slots} слотов)"
    else:
        plan = parts[2]
        user_id = int(parts[3])
        update_user_subscription(user_id, plan, 30)
        plan_display = plan.upper()
    
    # Update the callback message
    await callback.message.edit_text(
        f"✅ **Платеж одобрен!**\n"
        f"Пользователю `ID: {user_id}` активирован тариф **{plan_display}** на 30 дней.",
        parse_mode=ParseMode.MARKDOWN
    )
    
    # Notify user
    try:
        await client.send_message(
            chat_id=user_id,
            text=f"🎉 **Ваша подписка успешно активирована!**\n\n"
                 f"Тариф: **{plan_display}**\n"
                 f"Срок действия: **30 дней**.\n"
                 f"Спасибо за покупку! Теперь вы можете добавить свои аккаунты.",
            parse_mode=ParseMode.MARKDOWN
        )
    except Exception as e:
        logger.warning(f"Could not notify user {user_id} of approved payment: {e}")
        
    await callback.answer("Платеж одобрен")


async def handle_admin_decline_payment(client: Client, callback: CallbackQuery):
    user_id = int(callback.data.split("_")[2])
    
    await callback.message.edit_text(
        f"❌ **Платеж отклонен.**\n"
        f"Пользователь `ID: {user_id}` уведомлен.",
        parse_mode=ParseMode.MARKDOWN
    )
    
    try:
        await client.send_message(
            chat_id=user_id,
            text="❌ **Ваш платеж был отклонен администратором.**\n\n"
                 "Пожалуйста, убедитесь, что вы отправили корректный чек, или свяжитесь с поддержкой.",
            parse_mode=ParseMode.MARKDOWN
        )
    except Exception as e:
        logger.warning(f"Could not notify user {user_id} of declined payment: {e}")
        
    await callback.answer("Платеж отклонен")


async def show_admin_users(client: Client, callback: CallbackQuery):
    from db.models import get_db
    conn = get_db()
    rows = conn.execute("SELECT * FROM users ORDER BY registered_at DESC LIMIT 15").fetchall()
    
    text = "👥 **Управление пользователями (Последние 15):**\n\n"
    keyboard = InlineKeyboardMarkup([])
    
    for r in rows:
        usr = dict(r)
        status_emoji = "🟢" if usr["status"] == "active" else "🚫"
        plan = usr["plan"].upper()
        # Count accounts
        acc_count = get_user_accounts_count(usr["tg_id"])
        text += f"👤 `{usr['nickname']}` (ID: `{usr['tg_id']}`)\n   Тариф: `{plan}` | Аккаунтов: `{acc_count}` | {status_emoji}\n\n"
        keyboard.inline_keyboard.append([
            InlineKeyboardButton(f"⚙️ {usr['nickname'] or usr['tg_id']}", callback_data=f"adm_usr_det_{usr['tg_id']}")
        ])
        
    keyboard.inline_keyboard.append([
        InlineKeyboardButton("🔍 Найти по ID", callback_data="adm_usr_search"),
        InlineKeyboardButton("◀ Назад", callback_data="admin_panel")
    ])
    
    await callback.message.edit_text(text, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)
    await callback.answer()


async def show_admin_user_detail(client: Client, callback_or_message, target_tg_id: int):
    target = get_user(target_tg_id)
    if not target:
        msg = "❌ Пользователь не найден в базе данных."
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton("◀ Назад", callback_data="admin_users")
        ]])
        if isinstance(callback_or_message, CallbackQuery):
            await callback_or_message.message.edit_text(msg, reply_markup=keyboard)
        else:
            await callback_or_message.reply(msg, reply_markup=keyboard)
        return

    accounts = [a for a in get_all_accounts() if a.get("owner_tg_id") == target_tg_id]
    
    from datetime import datetime
    now_str = get_now().isoformat()
    trial_until = target.get("trial_until")
    sub_until = target.get("subscription_until")
    
    expiry_display = "истек"
    if target.get("plan") == "trial" and trial_until:
        if trial_until >= now_str:
            expiry_display = trial_until[:10]
    elif sub_until:
        if sub_until >= now_str:
            if sub_until.startswith("2099") or sub_until.startswith("22") or sub_until.startswith("21"):
                expiry_display = "Бессрочно (Вечная)"
            else:
                expiry_display = sub_until[:10]

    status_display = "Активен" if (trial_until and trial_until >= now_str) or (sub_until and sub_until >= now_str) else "Истек"
    if target.get("status") == "banned":
        status_display = "Заблокирован"

    text = (
        f"👤 **Управление пользователем**\n\n"
        f"├ **Имя:** `{target['nickname']}`\n"
        f"├ **Telegram ID:** `{target['tg_id']}`\n"
        f"├ **Статус:** `{status_display}`\n"
        f"├ **Тариф:** `{target['plan'].upper()}`\n"
        f"├ **Действует до:** `{expiry_display}`\n"
        f"└ **Количество аккаунтов:** `{len(accounts)}` / `{get_user_limit(target_tg_id)}`\n\n"
        f"**Привязанные аккаунты:**\n"
    )
    if not accounts:
        text += "Нет привязанных аккаунтов.\n"
    else:
        for idx, acc in enumerate(accounts, 1):
            text += f"`{idx}.` {acc['email']} (Ник: `{acc['nickname']}`)\n"

    ban_text = "🟢 Разбанить" if target.get("status") == "banned" else "🚫 Забанить"
    ban_action = f"adm_usr_unban_{target_tg_id}" if target.get("status") == "banned" else f"adm_usr_ban_{target_tg_id}"

    keyboard_rows = [
        [InlineKeyboardButton("➕ Добавить аккаунт", callback_data=f"adm_usr_addacc_{target_tg_id}"),
         InlineKeyboardButton(ban_text, callback_data=ban_action)],
        [InlineKeyboardButton("🥉 Bronze (5)", callback_data=f"adm_usr_setplan_start_{target_tg_id}"),
         InlineKeyboardButton("🥈 Silver (15)", callback_data=f"adm_usr_setplan_standard_{target_tg_id}"),
         InlineKeyboardButton("🥇 Gold (50)", callback_data=f"adm_usr_setplan_premium_{target_tg_id}")],
        [InlineKeyboardButton("⚙ Лимит слотов", callback_data=f"adm_usr_setlimit_{target_tg_id}"),
         InlineKeyboardButton("➕ Продлить 7д", callback_data=f"adm_usr_extend_7_{target_tg_id}"),
         InlineKeyboardButton("♾ Вечная", callback_data=f"adm_usr_extend_99999_{target_tg_id}")],
        [InlineKeyboardButton("❌ Сбросить подписку", callback_data=f"adm_usr_setplan_trial_{target_tg_id}")],
    ]
    # FIX: add per-account management buttons (the main admin complaint)
    if accounts:
        keyboard_rows.append([InlineKeyboardButton("─── Аккаунты пользователя ───", callback_data="noop")])
        for acc in accounts:
            acc_id = acc["id"]
            votes_now = acc.get("votes_today", 0)
            acc_status = acc.get("status", "active")
            acc_ban_label = "⛔" if acc_status == "banned" else "🚫"
            keyboard_rows.append([
                InlineKeyboardButton(f"🗑 #{acc_id}", callback_data=f"adm_usr_delacc_{acc_id}_{target_tg_id}"),
                InlineKeyboardButton(f"🔄 #{acc_id} ({votes_now})", callback_data=f"adm_usr_resetacc_{acc_id}_{target_tg_id}"),
                InlineKeyboardButton(f"{acc_ban_label} #{acc_id}", callback_data=f"adm_usr_banacc_{acc_id}_{target_tg_id}"),
                InlineKeyboardButton(f"📊 #{acc_id}", callback_data=f"adm_usr_accvotes_{acc_id}_{target_tg_id}"),
            ])
    keyboard_rows.append([InlineKeyboardButton("◀ Назад к списку", callback_data="admin_users")])
    keyboard = InlineKeyboardMarkup(keyboard_rows)
    
    if isinstance(callback_or_message, CallbackQuery):
        await callback_or_message.message.edit_text(text, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)
        await callback_or_message.answer()
    else:
        await callback_or_message.reply(text, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)


async def handle_admin_user_detail_callback(client: Client, callback: CallbackQuery):
    target_tg_id = int(callback.data.split("_")[-1])
    await show_admin_user_detail(client, callback, target_tg_id)


async def handle_admin_user_search_callback(client: Client, callback: CallbackQuery):
    user_id = callback.from_user.id
    set_pending_state("waiting_admin_search_user", user_id, "1")
    
    text = (
        "🔍 **Поиск пользователя**\n\n"
        "Отправьте мне в следующем сообщении Telegram ID пользователя."
    )
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("◀ Назад", callback_data="admin_users")
    ]])
    await callback.message.edit_text(text, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)
    await callback.answer()


async def handle_admin_user_ban_callback(client: Client, callback: CallbackQuery):
    parts = callback.data.split("_")
    ban = parts[2] == "ban"
    target_tg_id = int(parts[3])
    
    ban_user(target_tg_id, ban=ban)
    
    # Refresh screen
    await show_admin_user_detail(client, callback, target_tg_id)


async def handle_admin_user_addacc_callback(client: Client, callback: CallbackQuery):
    target_tg_id = int(callback.data.split("_")[-1])
    set_pending_state("waiting_admin_add_account", callback.from_user.id, str(target_tg_id))
    
    text = (
        f"➕ **Добавление аккаунта пользователю `{target_tg_id}`**\n\n"
        f"Отправьте данные аккаунта в формате:\n"
        f"`почта_mmotop:пароль_mmotop:ЛОГИН_ИЗ_ИГРЫ`\n\n"
        f"Вы можете прислать список аккаунтов (каждый с новой строки)."
    )
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("◀ Назад", callback_data=f"adm_usr_det_{target_tg_id}")
    ]])
    await callback.message.edit_text(text, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)
    await callback.answer()


async def handle_admin_user_setplan_callback(client: Client, callback: CallbackQuery):
    parts = callback.data.split("_")
    plan = parts[3]
    target_tg_id = int(parts[4])
    
    # 30 days default or 0 if trial reset
    days = 30 if plan != "trial" else 0
    
    if plan == "trial":
        from db.models import get_db
        conn = get_db()
        conn.execute(
            "UPDATE users SET plan='trial', trial_until=NULL, subscription_until=NULL, account_limit=3 WHERE tg_id=?",
            (target_tg_id,)
        )
        conn.commit()
    else:
        limits = {"start": 5, "standard": 15, "premium": 50}
        limit = limits.get(plan.lower(), 3)
        update_user_subscription(target_tg_id, plan, days, limit=limit)
        
    await show_admin_user_detail(client, callback, target_tg_id)


async def handle_admin_user_extend_callback(client: Client, callback: CallbackQuery):
    parts = callback.data.split("_")
    days = int(parts[3])
    target_tg_id = int(parts[4])
    
    user = get_user(target_tg_id)
    if user:
        from datetime import datetime, timedelta
        from db.models import get_db, get_now
        conn = get_db()
        current_sub = user.get("subscription_until") or user.get("trial_until")
        
        # Calculate new expiry
        if current_sub:
            try:
                base_dt = datetime.fromisoformat(current_sub)
                if base_dt < get_now():
                    base_dt = get_now()
            except Exception:
                base_dt = get_now()
        else:
            base_dt = get_now()
            
        new_expiry = (base_dt + timedelta(days=days)).isoformat()
        
        if user.get("plan") == "trial":
            conn.execute("UPDATE users SET trial_until=? WHERE tg_id=?", (new_expiry, target_tg_id))
        else:
            conn.execute("UPDATE users SET subscription_until=? WHERE tg_id=?", (new_expiry, target_tg_id))
        conn.commit()
        
        from db.models import add_audit_log
        add_audit_log(target_tg_id, "subscription_extended", f"Extended by {days} days to {new_expiry}")
        
    await show_admin_user_detail(client, callback, target_tg_id)
        
async def handle_admin_user_setlimit_callback(client: Client, callback: CallbackQuery):
    target_tg_id = int(callback.data.split("_")[3])
    set_pending_state("waiting_admin_setlimit_user", callback.from_user.id, str(target_tg_id))

    await callback.message.reply(
        f"⚙️ **Установка лимита слотов для пользователя {target_tg_id}**\n\n"
        f"Введите новое целое число лимита аккаунтов (например: `10`):",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("← Назад", callback_data=f"adm_usr_det_{target_tg_id}")
        ]]),
        parse_mode=ParseMode.MARKDOWN
    )
    await callback.answer()


# ─── Per-account management callbacks (Phase 1 fix) ───

async def handle_admin_user_delete_account_callback(client: Client, callback: CallbackQuery):
    """Soft-delete an account belonging to a user (admin action)."""
    parts = callback.data.split("_")
    acc_id = int(parts[3])
    target_tg_id = int(parts[4])

    from db.models import get_account
    acc = get_account(acc_id)
    if not acc or acc.get("owner_tg_id") != target_tg_id:
        await callback.answer("Аккаунт не найден или принадлежит другому юзеру", show_alert=True)
        return

    from db.models import delete_account
    delete_account(acc_id)
    add_audit_log(target_tg_id, "admin_deleted_account", f"acc_id={acc_id} email={acc.get('email','')}", admin_id=callback.from_user.id)

    await callback.answer(f"✅ Аккаунт #{acc_id} удалён", show_alert=True)
    await show_admin_user_detail(client, callback, target_tg_id)


async def handle_admin_user_reset_account_callback(client: Client, callback: CallbackQuery):
    """Reset votes_today for a specific account (force re-vote)."""
    parts = callback.data.split("_")
    acc_id = int(parts[3])
    target_tg_id = int(parts[4])

    from db.models import get_db
    conn = get_db()
    conn.execute("UPDATE accounts SET votes_today=0, last_vote=NULL WHERE id=?", (acc_id,))
    conn.commit()

    add_audit_log(target_tg_id, "admin_reset_account", f"acc_id={acc_id}", admin_id=callback.from_user.id)

    await callback.answer(f"🔄 votes_today сброшен для аккаунта #{acc_id}", show_alert=True)
    await show_admin_user_detail(client, callback, target_tg_id)


async def handle_admin_user_ban_account_callback(client: Client, callback: CallbackQuery):
    """Toggle per-account status between active/banned."""
    parts = callback.data.split("_")
    acc_id = int(parts[3])
    target_tg_id = int(parts[4])

    from db.models import get_account
    acc = get_account(acc_id)
    if not acc or acc.get("owner_tg_id") != target_tg_id:
        await callback.answer("Аккаунт не найден", show_alert=True)
        return

    new_status = "banned" if acc.get("status") != "banned" else "active"
    from db.models import get_db
    conn = get_db()
    conn.execute("UPDATE accounts SET status=? WHERE id=?", (new_status, acc_id))
    conn.commit()

    add_audit_log(target_tg_id, f"admin_account_{new_status}", f"acc_id={acc_id}", admin_id=callback.from_user.id)

    emoji = "⛔" if new_status == "banned" else "🟢"
    await callback.answer(f"{emoji} Аккаунт #{acc_id} → {new_status}", show_alert=True)
    await show_admin_user_detail(client, callback, target_tg_id)


async def handle_admin_user_account_votes_callback(client: Client, callback: CallbackQuery):
    """Show recent votes for a specific account."""
    parts = callback.data.split("_")
    acc_id = int(parts[3])
    target_tg_id = int(parts[4])

    from db.models import get_db
    conn = get_db()
    rows = conn.execute(
        "SELECT id, voted_at, confirmed, error FROM votes WHERE account_id=? ORDER BY id DESC LIMIT 10",
        (acc_id,),
    ).fetchall()

    if not rows:
        text = f"📊 **История голосов для аккаунта #{acc_id}**\n\n_Нет голосов._"
    else:
        text = f"📊 **История голосов для аккаунта #{acc_id}** (последние 10)\n\n"
        for r in rows:
            v_id, voted_at, confirmed, error = r["id"], r["voted_at"], r["confirmed"], r["error"]
            status = "✅" if confirmed else ("❌" if error else "⏳")
            err = f" — {error[:50]}" if error else ""
            text += f"{status} `#{v_id}` {voted_at}{err}\n"

    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("◀ Назад к юзеру", callback_data=f"adm_usr_det_{target_tg_id}")
    ]])
    await callback.message.edit_text(text, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)
    await callback.answer()


async def handle_callback(client: Client, callback: CallbackQuery):
    data = callback.data
    user_id = callback.from_user.id

    # Clear pending text input states upon navigation
    clear_user_navigation_state(user_id)

    if data.startswith("shoot_acc_"):
        try:
            acc_id = int(data.split("_")[-1])
            await run_screenshot_for_account(client, callback, acc_id)
        except Exception as e:
            logger.error(f"Error handling shoot_acc callback: {e}")
            await callback.answer("Ошибка при обработке скриншота", show_alert=True)
        return

    if data.startswith("activate_acc_"):
        try:
            acc_id = int(data.split("_")[-1])
            from db.models import get_db, get_account
            acc = get_account(acc_id)
            if acc:
                if acc.get("owner_tg_id") == user_id or await is_admin_user(user_id):
                    conn = get_db()
                    conn.execute("UPDATE accounts SET status='active', last_vote=NULL WHERE id=?", (acc_id,))
                    conn.commit()
                    await callback.message.edit_text(
                        f"✅ **Аккаунт `{acc['email']}` успешно активирован!**\n"
                        f"Автоматическое голосование для него возобновлено. Бот попробует проголосовать при следующем запуске.",
                        parse_mode=ParseMode.MARKDOWN
                    )
                    await callback.answer("Аккаунт активирован", show_alert=True)
                else:
                    await callback.answer("⛔ У вас нет прав на этот аккаунт", show_alert=True)
            else:
                await callback.answer("Аккаунт не найден", show_alert=True)
        except Exception as e:
            logger.error(f"Error activating account: {e}")
            await callback.answer("Ошибка активации аккаунта", show_alert=True)
        return

    # Public callbacks (any user)
    if data.startswith("user_sub_slots_") or data in ("user_cabinet", "alert_account", "check_vote", "request_screenshot",
                "back_main", "help", "edit_my_account", "user_add_acc",
                "user_proxy_menu", "user_del_acc", "user_accounts_menu",
                "user_subscription", "user_votes_history"):
        handlers = {
            "user_cabinet": user_cabinet,
            "alert_account": alert_account_prompt,
            "check_vote": check_user_vote,
            "request_screenshot": request_user_screenshot,
            "back_main": back_to_main,
            "help": show_help,
            "edit_my_account": prompt_edit_my_account,
            "user_add_acc": prompt_user_add_account,
            "user_proxy_menu": prompt_user_proxy_menu,
            "user_del_acc": prompt_user_delete_account,
            "user_accounts_menu": user_accounts_menu,
            "user_subscription": user_subscription,
            "user_votes_history": user_votes_history_cb,
        }
        handler = handlers.get(data)
        if data.startswith("user_sub_slots_"):
            handler = user_subscription
        if handler:
            await handler(client, callback)
        return

    if data.startswith("buy_plan_"):
        # FIX: buy_plan_checkout was never defined; stub prevents NameError
        logger.warning(f"buy_plan_* callback received but not implemented: {data!r}")
        await callback.answer("Покупка тарифа в разработке. Используйте '💳 Купить подписку'.", show_alert=True)
        return

    if data.startswith("submit_receipt_"):
        await prompt_submit_receipt(client, callback)
        return

    # Admin-only callbacks
    if not await is_admin_user(user_id):
        await callback.answer("⛔ Доступ только администратору", show_alert=True)
        return

    if data.startswith("adm_app_"):
        await handle_admin_approve_payment(client, callback)
        return

    if data.startswith("adm_dec_"):
        await handle_admin_decline_payment(client, callback)
        return

    if data.startswith("adm_usr_setlimit_"):
        await handle_admin_user_setlimit_callback(client, callback)
        return

    if data == "admin_users":
        await show_admin_users(client, callback)
        return

    if data.startswith("adm_usr_det_"):
        await handle_admin_user_detail_callback(client, callback)
        return

    if data == "adm_usr_search":
        await handle_admin_user_search_callback(client, callback)
        return

    if data.startswith("adm_usr_ban_") or data.startswith("adm_usr_unban_"):
        await handle_admin_user_ban_callback(client, callback)
        return

    if data.startswith("adm_usr_addacc_"):
        await handle_admin_user_addacc_callback(client, callback)
        return

    if data.startswith("adm_usr_setplan_"):
        await handle_admin_user_setplan_callback(client, callback)
        return

    if data.startswith("adm_usr_extend_"):
        await handle_admin_user_extend_callback(client, callback)
        return

    if data.startswith("adm_usr_delacc_"):
        await handle_admin_user_delete_account_callback(client, callback)
        return

    if data.startswith("adm_usr_resetacc_"):
        await handle_admin_user_reset_account_callback(client, callback)
        return

    if data.startswith("adm_usr_banacc_"):
        await handle_admin_user_ban_account_callback(client, callback)
        return

    if data.startswith("adm_usr_accvotes_"):
        await handle_admin_user_account_votes_callback(client, callback)
        return

    if data == "noop":
        await callback.answer()
        return

    if data == "admin_chk_vote_all":
        await handle_admin_check_vote_all(client, callback)
        return

    if data == "admin_scr_lk_all":
        await handle_admin_screenshot_all(client, callback)
        return

    if data.startswith("admin_chk_vote_"):
        await handle_admin_check_vote(client, callback)
        return

    if data.startswith("admin_scr_lk_"):
        await handle_admin_screenshot_lk(client, callback)
        return

    if data.startswith("scrape_src_"):
        await handle_scrape_proxies_by_src(client, callback)
        return

    handlers = {
        "admin_panel": show_admin_panel,
        "admin_accounts": show_admin_accounts,
        "admin_check_vote_list": show_admin_check_vote_list,
        "admin_screenshot_lk_list": show_admin_screenshot_lk_list,
        "admin_proxies": show_admin_proxies,
        "start_voting": start_voting,
        "stop_voting": stop_voting,
        "weekly_report": show_weekly_report,
        "show_logs": show_logs,
        "show_db_logs": show_db_logs,
        "show_file_logs": show_file_logs,
        "add_account": prompt_add_account,
        "add_proxy": prompt_add_proxy,
        "prompt_scrape_sources": prompt_scrape_sources,
        "scrape_proxies": handle_scrape_proxies,
        "check_all_proxies": handle_check_all_proxies,
        "check_new_proxies": handle_check_all_proxies,
        "check_working_proxies": handle_check_all_proxies,
        "delete_account": prompt_delete_account,
        "edit_account": prompt_edit_account,
        "assign_proxy": prompt_assign_proxy,
        "update_bot": update_bot_from_github,
        "delete_failed_proxies": handle_delete_failed_proxies,
        "delete_all_proxies": handle_delete_all_proxies,
        "reset_accounts_status": handle_reset_accounts_status,
        "force_reset_all_accounts": handle_force_reset_all_accounts,
        "admin_time_settings": show_time_settings,
        "edit_vote_time": prompt_edit_vote_time,
        "restart_bot": restart_bot,
    }

    handler = handlers.get(data)
    if handler:
        await handler(client, callback)
    else:
        await callback.answer("Неизвестная команда")


# ─── USER CABINET ───

async def get_user_cabinet_data(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    """Helper to generate text and keyboard for the main user cabinet menu"""
    user = get_user(user_id)
    if not user:
        add_user(user_id, f"User_{user_id}")
        user = get_user(user_id)

    is_adm = await is_admin_user(user_id)
    plan = user.get("plan", "trial")
    limit = get_user_limit(user_id)
    count = get_user_accounts_count(user_id)

    # Expiry info
    from datetime import datetime
    now_str = get_now().isoformat()
    trial_until = user.get("trial_until")
    sub_until = user.get("subscription_until")
    
    plan_names = {
        "trial": "Пробный (Trial)",
        "start": "Bronze (Старт)",
        "standard": "Silver (Стандарт)",
        "premium": "Gold (Премиум)"
    }
    plan_display = plan_names.get(plan.lower(), plan.upper())
    
    expiry_display = "истек"
    if plan.lower() == "trial" and trial_until:
        if trial_until >= now_str:
            expiry_display = trial_until[:10]
    elif sub_until:
        if sub_until >= now_str:
            if sub_until.startswith("2099") or sub_until.startswith("22") or sub_until.startswith("21"):
                expiry_display = "Бессрочно (Вечная)"
            else:
                expiry_display = sub_until[:10]

    status_display = "🟢 Активен" if (trial_until and trial_until >= now_str) or (sub_until and sub_until >= now_str) else "🔴 Истек / Требуется оплата"
    if user.get("status") == "banned":
        status_display = "🚫 Заблокирован"

    text = (
        f"👤 **Личный Кабинет**\n\n"
        f"├ 👤 Пользователь: `{user.get('nickname') or user_id}`\n"
        f"├ 🚦 Статус: **{status_display}**\n"
        f"├ 💳 Тариф: **{plan_display}**\n"
        f"├ 📅 Действует до: `{expiry_display}`\n"
        f"└ 🗄 Слоты аккаунтов: `{count} / {limit}`\n\n"
        f"Выберите нужный раздел:"
    )

    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("👤 Мои аккаунты", callback_data="user_accounts_menu")],
        [InlineKeyboardButton("💳 Подписка и Тарифы", callback_data="user_subscription")],
        [InlineKeyboardButton("📊 История голосований", callback_data="user_votes_history")],
        [InlineKeyboardButton("❓ Справка", callback_data="help"),
         InlineKeyboardButton("🏠 Главное меню", callback_data="back_main")]
    ])

    if is_adm:
        keyboard.inline_keyboard.insert(-2,
            [InlineKeyboardButton("📊 Админ-панель", callback_data="admin_panel")]
        )

    return text, keyboard


async def user_cabinet(client: Client, callback: CallbackQuery):
    """User personal cabinet — shows main cabinet dashboard"""
    user_id = callback.from_user.id
    text, keyboard = await get_user_cabinet_data(user_id)
    
    is_media = (callback.message.photo is not None or callback.message.document is not None or callback.message.video is not None or callback.message.animation is not None)
    if is_media:
        try:
            await callback.message.delete()
        except Exception as e:
            logger.warning(f"Failed to delete media message in user_cabinet: {e}")
        await client.send_message(
            chat_id=callback.message.chat.id,
            text=text[:4000],
            reply_markup=keyboard,
            parse_mode=ParseMode.MARKDOWN
        )
    else:
        await callback.message.edit_text(text[:4000], reply_markup=keyboard,
                                          parse_mode=ParseMode.MARKDOWN)
    await callback.answer()


async def user_accounts_menu(client: Client, callback: CallbackQuery):
    """Accounts submenu — lists the accounts and their statuses"""
    user_id = callback.from_user.id
    accounts = [a for a in get_all_accounts() if a.get("owner_tg_id") == user_id]
    
    text = "👤 **Управление вашими аккаунтами MMOTOP**\n\n"
    
    if not accounts:
        text += (
            "У вас пока нет привязанных аккаунтов.\n\n"
            "**Как добавить:**\n"
            "Нажмите кнопку `➕ Добавить аккаунт` ниже или отправьте мне сообщение в формате:\n"
            "`почта_mmotop:пароль_mmotop:ЛОГИН_ИЗ_ИГРЫ`\n\n"
            "Пример:\n"
            "`saneagordon@gmail.com:mypass123:hungryy`"
        )
    else:
        from db.models import get_db
        from datetime import datetime, timedelta
        conn = get_db()
        msk_now = datetime.utcnow() + timedelta(hours=3)
        today_iso = msk_now.strftime("%Y-%m-%d")

        for acc in accounts:
            last_vote_row = conn.execute(
                "SELECT * FROM votes WHERE account_id=? ORDER BY id DESC LIMIT 1",
                (acc["id"],)
            ).fetchone()
            
            is_today = False
            vote = None
            if last_vote_row:
                vote = dict(last_vote_row)
                try:
                    dt = datetime.fromisoformat(vote["voted_at"])
                    if dt.tzinfo is None:
                        dt = dt.astimezone()
                    import pytz
                    dt_msk = dt.astimezone(pytz.timezone("Europe/Moscow"))
                    vote_date_str = dt_msk.strftime("%Y-%m-%d")
                except Exception:
                    vote_date_str = vote["voted_at"].replace("T", " ").split(" ")[0]
                is_today = (vote_date_str == today_iso)

            if is_today and vote:
                if vote["confirmed"]:
                    daily_status = "✅ Засчитан"
                elif vote["error"]:
                    daily_status = f"❌ Не засчитан ({vote['error'][:50]})"
                else:
                    daily_status = "⏳ Ожидает подтверждения"
            else:
                daily_status = "⚪️ Еще не голосовал"

            last_vote = acc["last_vote"][:16] if acc["last_vote"] else "никогда"
            status_emoji = "🟢" if acc["status"] == "active" else "🔴"
            proxy_info = f"`{acc.get('proxy')[:30]}...`" if acc.get('proxy') else "🆓 бесплатные из базы"
            
            text += (
                f"🔹 **{acc['nickname'] or acc['email']}**\n"
                f"   ├ 📧 Email: `{acc['email']}`\n"
                f"   ├ 📅 Последний голос: `{last_vote}`\n"
                f"   ├ 🌐 Прокси: {proxy_info}\n"
                f"   ├ 🚦 Статус: `{acc['status']}` {status_emoji}\n"
                f"   └ 📊 Сегодняшний голос: **{daily_status}**\n\n"
            )

    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ Добавить аккаунт", callback_data="user_add_acc"),
         InlineKeyboardButton("✏️ Изменить данные", callback_data="edit_my_account")],
        [InlineKeyboardButton("⚙️ Личный прокси", callback_data="user_proxy_menu"),
         InlineKeyboardButton("❌ Удалить аккаунт", callback_data="user_del_acc")],
        [InlineKeyboardButton("🔄 Проверить голоса", callback_data="check_vote"),
         InlineKeyboardButton("📸 Скриншот", callback_data="request_screenshot")],
        [InlineKeyboardButton("◀ Назад в кабинет", callback_data="user_cabinet")]
    ])
    
    await callback.message.edit_text(text[:4000], reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)
    await callback.answer()


async def user_subscription(client: Client, callback: CallbackQuery):
    """User subscription status and purchase tariffs menu"""
    user_id = callback.from_user.id
    user = get_user(user_id)
    if not user:
        add_user(user_id, callback.from_user.first_name or f"User_{user_id}")
        user = get_user(user_id)
        
    plan = user.get("plan", "trial")
    current_limit = get_user_limit(user_id)
    count = get_user_accounts_count(user_id)
    
    # Check if we are adjusting slot count
    slots = current_limit
    if callback.data.startswith("user_sub_slots_"):
        try:
            slots = int(callback.data.split("_")[3])
        except Exception:
            pass
    # Restrict slot count between 1 and 1000
    slots = max(1, min(slots, 1000))
    
    from datetime import datetime
    now_str = get_now().isoformat()
    trial_until = user.get("trial_until")
    sub_until = user.get("subscription_until")
    
    expiry_display = "истек"
    if plan.lower() == "trial" and trial_until:
        if trial_until >= now_str:
            expiry_display = trial_until[:10]
    elif sub_until:
        if sub_until >= now_str:
            if sub_until.startswith("2099") or sub_until.startswith("22") or sub_until.startswith("21"):
                expiry_display = "Бессрочно (Вечная)"
            else:
                expiry_display = sub_until[:10]

    plan_names = {
        "trial": "Пробный (Trial)",
        "paid": "Оплаченный (Paid)",
        "start": "Bronze (Старт)",
        "standard": "Silver (Стандарт)",
        "premium": "Gold (Премиум)"
    }
    plan_display = plan_names.get(plan.lower(), plan.upper())
    
    price = 300 + (slots - 1) * 50
    
    text = (
        f"💳 **Управление подпиской (Оплата в голде)**\n\n"
        f"Текущий тариф: **{plan_display}**\n"
        f"Действует до: `{expiry_display}`\n"
        f"Использовано слотов: `{count} / {current_limit}`\n\n"
        f"Вы можете выбрать количество слотов для покупки/продления на 30 дней:\n"
        f"Количество слотов: **{slots}**\n"
        f"Стоимость подписки: **{price} голды** *(300 голды за 1-й слот + 50 голды за каждый дополнительный твин)*\n\n"
        f"Используйте кнопки `[-]` и `[+]` ниже для выбора количества слотов:"
    )
    
    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("➖ 1 слот", callback_data=f"user_sub_slots_{slots - 1}"),
            InlineKeyboardButton("➕ 1 слот", callback_data=f"user_sub_slots_{slots + 1}")
        ],
        [InlineKeyboardButton("📥 Запросить активацию (оплата голдой)", callback_data=f"submit_receipt_slots_{slots}")],
        [InlineKeyboardButton("← Назад в кабинет", callback_data="user_cabinet")]
    ])
    
    await callback.message.edit_text(text, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)
    await callback.answer()


async def prompt_submit_receipt(client: Client, callback: CallbackQuery):
    """Show admin contact flow for subscription activation."""
    data = callback.data
    # data is submit_receipt_slots_{slots} or submit_receipt_{plan}
    if "slots_" in data:
        try:
            slots = int(data.split("_")[3])
        except Exception:
            slots = 1
        details_text = build_payment_details_from_plan(f"slots_{slots}")
    else:
        details_text = build_payment_details_from_plan(data.replace("submit_receipt_", ""))
        
    user_id = callback.from_user.id
    set_setting(f"waiting_receipt_{user_id}", "")
    text = build_payment_contact_text(details_text)
    keyboard = build_admin_contact_keyboard(back_callback="user_subscription")
    
    await callback.message.edit_text(text, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)
    await callback.answer()


async def process_receipt_upload(client: Client, message: Message, user_id: int, plan: str, text_content=None, photo_file_id=None, document_file_id=None):
    """Legacy fallback: payment confirmation is handled through direct admin contact."""
    set_setting(f"waiting_receipt_{user_id}", "")
    await message.reply(
        build_payment_contact_text(build_payment_details_from_plan(plan)),
        reply_markup=build_admin_contact_keyboard(back_callback="user_subscription"),
        parse_mode=ParseMode.MARKDOWN
    )



def sync_check_user_vote(acc: dict) -> dict:
    from engine.voter import VoteEngine
    from db.models import get_db
    from utils.proxy import resolve_and_verify_proxy
    import re
    from datetime import datetime, timedelta
    import config
    
    result = {"success": False, "error": "", "details": ""}
    
    proxy = ""
    if config.USE_PROXY:
        proxy = resolve_and_verify_proxy(acc.get("proxy", ""), force_check=True)
        # If proxy check failed for custom proxy, try a fallback from the pool
        if not proxy and acc.get("proxy"):
            proxy = resolve_and_verify_proxy("", force_check=True)
        if not proxy:
            result["error"] = "нет доступных рабочих прокси"
            return result

    engine = VoteEngine()
    try:
        engine._create_driver(proxy=proxy)
        if engine.login(acc["email"], acc["password"]):
            engine.driver.get(f"{config.MMOTOP_URL}/users/votes")
            engine._random_delay(3, 5)
            
            html = engine.driver.page_source
            tbody_match = re.search(r'<tbody>(.*?)</tbody>', html, re.DOTALL | re.IGNORECASE)
            parsed_ok = False
            
            conn = get_db()
            
            if tbody_match:
                tbody_html = tbody_match.group(1)
                rows = re.findall(r'<tr[^>]*>(.*?)</tr>', tbody_html, re.DOTALL | re.IGNORECASE)
                
                data_rows = []
                for row in rows:
                    cells = re.findall(r'<td[^>]*>(.*?)</td>', row, re.DOTALL | re.IGNORECASE)
                    if len(cells) >= 4:
                        data_rows.append(cells)
                
                if data_rows:
                    cells = data_rows[0]
                    date_str = re.sub(r'<[^>]+>', '', cells[0]).strip()
                    server_str = re.sub(r'<[^>]+>', '', cells[1]).strip()
                    nick_str = re.sub(r'<[^>]+>', '', cells[2]).strip()
                    type_str = re.sub(r'<[^>]+>', '', cells[3]).strip()
                    
                    msk_now = datetime.utcnow() + timedelta(hours=3)
                    today_msk_str = msk_now.strftime("%d-%m-%Y")
                    
                    if today_msk_str in date_str:
                        result["success"] = True
                        result["details"] = f"✅ **{acc['nickname'] or acc['email']}**: голос **засчитан** на сайте! (Ник в игре: `{nick_str}`)"
                        conn.execute(
                            "UPDATE votes SET confirmed=1, confirmed_at=?"
                            "WHERE account_id=? AND confirmed=0",
                            (datetime.now().isoformat(), acc["id"])
                        )
                        conn.commit()
                    else:
                        result["error"] = f"голоса за сегодня ({today_msk_str}) нет в истории на сайте"
                        conn.execute(
                            "UPDATE votes SET confirmed=0, error=? "
                            "WHERE account_id=? AND id = (SELECT id FROM votes WHERE account_id=? ORDER BY id DESC LIMIT 1)",
                            ("Голоса нет в истории за сегодня", acc["id"], acc["id"])
                        )
                        conn.commit()
                    parsed_ok = True
                else:
                    msk_now = datetime.utcnow() + timedelta(hours=3)
                    today_msk_str = msk_now.strftime("%d-%m-%Y")
                    result["error"] = f"история голосов пуста (нет голоса за {today_msk_str})"
                    conn.execute(
                        "UPDATE votes SET confirmed=0, error=? "
                        "WHERE account_id=? AND id = (SELECT id FROM votes WHERE account_id=? ORDER BY id DESC LIMIT 1)",
                        ("История голосов пуста", acc["id"], acc["id"])
                    )
                    conn.commit()
                    parsed_ok = True
                    
            if not parsed_ok:
                result["error"] = "не удалось прочитать таблицу истории голосов"
        else:
            result["error"] = engine.last_login_error or "не удалось войти"
        engine.close()
    except Exception as e:
        result["error"] = f"ошибка — `{str(e)[:80]}`"
        try:
            engine.close()
        except:
            pass
            
    return result


def sync_run_screenshot_for_account(acc: dict, acc_id: int) -> dict:
    from engine.voter import VoteEngine
    from utils.proxy import resolve_and_verify_proxy
    import os
    from datetime import datetime
    
    result = {"success": False, "filepath": "", "error": "", "login_success": False}
    
    proxy = ""
    if config.USE_PROXY:
        proxy = resolve_and_verify_proxy(acc.get("proxy", ""), force_check=True)
        # If proxy check failed for custom proxy, try a fallback from the pool
        if not proxy and acc.get("proxy"):
            proxy = resolve_and_verify_proxy("", force_check=True)
        if not proxy:
            result["error"] = "нет доступных рабочих прокси"
            return result

    engine = VoteEngine()
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    try:
        engine._create_driver(proxy=proxy)
        login_success = False
        try:
            login_success = engine.login(acc["email"], acc["password"])
        except Exception as lex:
            logger.error(f"Login attempt threw exception for screenshot: {lex}")
            
        result["login_success"] = login_success
        
        if login_success:
            engine.driver.get(f"{config.MMOTOP_URL}/users/votes")
            engine._random_delay(4, 6)
            
            filename = f"votes_page_{acc_id}_{ts}.png"
            filepath = os.path.join("screenshots", filename)
            os.makedirs("screenshots", exist_ok=True)
            engine.driver.save_screenshot(filepath)
            engine.logout()
            engine.close()
            
            result["success"] = True
            result["filepath"] = filepath
        else:
            filepath = ""
            if engine.driver:
                try:
                    filename = f"login_failed_{acc_id}_{ts}.png"
                    filepath = os.path.join("screenshots", filename)
                    os.makedirs("screenshots", exist_ok=True)
                    engine.driver.save_screenshot(filepath)
                except Exception as sex:
                    logger.error(f"Failed to capture login error screenshot: {sex}")
            engine.close()
            result["filepath"] = filepath
            result["error"] = engine.last_login_error or "Не удалось авторизоваться"
    except Exception as e:
        result["error"] = str(e)[:150]
        try:
            engine.close()
        except:
            pass
            
    return result


async def check_user_vote(client: Client, callback: CallbackQuery):
    """Check vote status on mmotop.ru/users/votes for user's accounts"""
    user_id = callback.from_user.id
    accounts = [a for a in get_all_accounts() if a.get("owner_tg_id") == user_id]

    if not accounts:
        await callback.answer("У вас нет аккаунтов", show_alert=True)
        return

    await callback.message.edit_text(
        "🔄 **Проверка голосов...**\n\n"
        "Бот заходит на mmotop.ru под каждым аккаунтом "
        "и проверяет статус голоса. Это может занять время...",
        parse_mode=ParseMode.MARKDOWN
    )
    await callback.answer()

    results = []

    for acc in accounts:
        res = await asyncio.to_thread(sync_check_user_vote, acc)
        if res["success"]:
            results.append(res["details"])
        else:
            results.append(f"❌ **{acc['nickname'] or acc['email']}**: {res['error']}")

    text = "📋 **Результаты проверки:**\n\n" + "\n".join(results)
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("◀ В личный кабинет", callback_data="user_cabinet")],
    ])

    await callback.message.edit_text(text[:4000], reply_markup=keyboard,
                                      parse_mode=ParseMode.MARKDOWN)


async def request_user_screenshot(client: Client, callback: CallbackQuery):
    """Show a menu of accounts to choose which one to make a screenshot for"""
    user_id = callback.from_user.id
    accounts = [a for a in get_all_accounts() if a.get("owner_tg_id") == user_id]

    if not accounts:
        await callback.answer("У вас нет аккаунтов для скриншота", show_alert=True)
        return

    text = (
        "📸 **Создание скриншота**\n\n"
        "Выберите аккаунт, для которого вы хотите сделать скриншот истории голосов на MMOTOP:"
    )
    
    keyboard = InlineKeyboardMarkup([])
    for acc in accounts:
        btn_text = f"👤 {acc['nickname'] or acc['email']}"
        keyboard.inline_keyboard.append([
            InlineKeyboardButton(btn_text, callback_data=f"shoot_acc_{acc['id']}")
        ])
    
    keyboard.inline_keyboard.append([
        InlineKeyboardButton("◀ В личный кабинет", callback_data="user_cabinet")
    ])

    await callback.message.edit_text(text, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)
    await callback.answer()


async def run_screenshot_for_account(client: Client, callback: CallbackQuery, acc_id: int):
    """Actually login and take screenshot for the specified account ID"""
    user_id = callback.from_user.id
    acc = get_account(acc_id)
    
    if not acc or acc.get("owner_tg_id") != user_id:
        await callback.answer("Аккаунт не найден или не принадлежит вам", show_alert=True)
        return

    await callback.message.edit_text(
        f"📸 **Создание скриншота для {acc['nickname'] or acc['email']}...**\n\n"
        "Бот заходит на сайт и делает скриншот страницы с голосами.\n"
        "Это может занять 20-30 секунд...",
        parse_mode=ParseMode.MARKDOWN
    )
    await callback.answer()

    res = await asyncio.to_thread(sync_run_screenshot_for_account, acc, acc_id)
    
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    if res["success"]:
        await client.send_photo(
            user_id,
            photo=res["filepath"],
            caption=f"📸 **Скриншот страницы голосов для {acc['nickname'] or acc['email']}**",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("◀ В личный кабинет", callback_data="user_cabinet")
            ]]),
            parse_mode=ParseMode.MARKDOWN
        )

        await callback.message.edit_text(
            "✅ **Скриншот отправлен!**\n"
            "Проверь, отображаются ли твои голоса.",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("◀ В личный кабинет", callback_data="user_cabinet")
            ]]),
            parse_mode=ParseMode.MARKDOWN
        )
    else:
        if res["filepath"] and os.path.exists(res["filepath"]):
            await client.send_photo(
                user_id,
                photo=res["filepath"],
                caption=f"❌ **Ошибка входа**\nНе удалось авторизоваться под {acc['email']}. Посмотрите скриншот экрана ошибки выше.",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("◀ Назад в кабинет", callback_data="user_cabinet")
                ]]),
                parse_mode=ParseMode.MARKDOWN
            )
        
        await callback.message.edit_text(
            f"❌ **Ошибка входа для {acc['nickname'] or acc['email']}**\n"
            f"Не удалось войти на сайт. Проверь логин/пароль. Причина: {res['error']}",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("◀ Назад в кабинет", callback_data="user_cabinet")
            ]]),
            parse_mode=ParseMode.MARKDOWN
        )


async def alert_account_prompt(client: Client, callback: CallbackQuery):
    """Ask user which account has a problem"""
    user_id = callback.from_user.id
    accounts = [a for a in get_all_accounts() if a.get("owner_tg_id") == user_id]

    if not accounts:
        await callback.answer("У вас нет аккаунтов", show_alert=True)
        return

    text = "⚠️ **Отправка алерта**\n\n"
    text += "Напишите номер аккаунта и описание проблемы:\n\n"
    for i, acc in enumerate(accounts, 1):
        text += f"`{i}`. {acc['nickname'] or acc['email']} — {acc['status']}\n"
    text += "\nПример: `1: не голосует уже 2 дня`"

    await callback.message.edit_text(
        text,
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("◀ Назад", callback_data="user_cabinet")
        ]]),
        parse_mode=ParseMode.MARKDOWN
    )
    await callback.answer()

    # Store temporary state — next text message from this user is the alert
    set_setting(f"alert_{user_id}", "waiting")


async def handle_alert_message(client: Client, message: Message):
    """Handle alert text from user"""
    user_id = message.from_user.id
    status = get_setting(f"alert_{user_id}", "")

    if status != "waiting":
        return

    # Process alert
    accounts = [a for a in get_all_accounts() if a.get("owner_tg_id") == user_id]
    text = message.text.strip()

    # Parse: "1: голос не засчитан" or just free text
    alert_msg = (
        f"⚠️ **Алерт от пользователя**\n\n"
        f"Пользователь: `{message.from_user.first_name}` (ID: `{user_id}`)\n"
        f"Сообщение: `{text}`\n"
        f"Аккаунтов: `{len(accounts)}`"
    )

    # Send to admins
    for admin_id in config.ADMIN_IDS:
        try:
            await client.send_message(admin_id, alert_msg, parse_mode=ParseMode.MARKDOWN)
        except:
            pass

    # Clear alert state
    set_setting(f"alert_{user_id}", "")

    await message.reply(
        "✅ **Алерт отправлен администратору!**\n"
        "Он рассмотрит проблему в ближайшее время.",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("◀ В личный кабинет", callback_data="user_cabinet")
        ]]),
        parse_mode=ParseMode.MARKDOWN
    )


# ─── USER CABINET INTERACTIONS ───

async def prompt_user_add_account(client: Client, callback: CallbackQuery):
    """Prompt user to add a new account"""
    user_id = callback.from_user.id
    text = (
        "➕ **Добавление нового аккаунта MMOTOP**\n\n"
        "Отправьте мне сообщение в формате:\n"
        "`почта_mmotop:пароль_mmotop:ЛОГИН_ИЗ_ИГРЫ`\n\n"
        "**Где:**\n"
        "• `почта_mmotop` — почта от вашего аккаунта MMOTOP\n"
        "• `пароль_mmotop` — пароль от вашего аккаунта MMOTOP\n"
        "• `ЛОГИН_ИЗ_ИГРЫ` — имя вашего персонажа (игровой ник), за которого бот будет голосовать\n\n"
        "**Пример:**\n"
        "`saneagordon@gmail.com:mypass123:hungryy`"
    )
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("◀ В личный кабинет", callback_data="user_cabinet")
    ]])
    await callback.message.edit_text(text, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)
    await callback.answer()


async def prompt_user_proxy_menu(client: Client, callback: CallbackQuery):
    """Prompt user to set proxy for their accounts"""
    user_id = callback.from_user.id
    accounts = [a for a in get_all_accounts() if a.get("owner_tg_id") == user_id]

    if not accounts:
        await callback.answer("У вас нет аккаунтов для настройки прокси", show_alert=True)
        return

    # Enable edit status so the bot listens for proxy input
    set_setting(f"edit_user_{user_id}", "1")

    text = "⚙️ **Настройка личных прокси**\n\n"
    text += (
        "Вы можете привязать свой прокси к каждому аккаунту.\n\n"
    )
    text += "**Ваши аккаунты:**\n"
    for i, acc in enumerate(accounts, 1):
        pr = acc.get("proxy") or "бесплатные прокси бота"
        text += f"`{i}.` {acc['email']} (Ник: `{acc['nickname']}`) — прокси: `{pr}`\n"

    text += (
        "\n**Чтобы привязать/изменить прокси для конкретного аккаунта, отправьте:**\n"
        "`НОМЕР:4:прокси`\n"
        "*(Например: `1:4:socks5://user:pass@12.34.56.78:1080`)*\n\n"
        "**Чтобы сбросить прокси и использовать бесплатные:**\n"
        "`НОМЕР:4:delete`\n\n"
        "**Чтобы загрузить прокси списком (каждый с новой строки):**\n"
        "Отправьте список прокси, и они автоматически распределятся по вашим аккаунтам по порядку.\n"
        "*(Пример списка:\n"
        "`socks5://user:pass@1.1.1.1:1080`\n"
        "`socks5://user:pass@2.2.2.2:1080`)*"
    )

    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("◀ В личный кабинет", callback_data="user_cabinet")
    ]])
    await callback.message.edit_text(text, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)
    await callback.answer()


async def prompt_user_delete_account(client: Client, callback: CallbackQuery):
    """Prompt user to delete one of their accounts"""
    user_id = callback.from_user.id
    accounts = [a for a in get_all_accounts() if a.get("owner_tg_id") == user_id]

    if not accounts:
        await callback.answer("У вас нет привязанных аккаунтов", show_alert=True)
        return

    text = "❌ **Удаление аккаунта**\n\n"
    text += "Внимание! Это действие удалит ваш аккаунт из бота навсегда.\n\n"
    text += "**Ваши аккаунты:**\n"
    for i, acc in enumerate(accounts, 1):
        text += f"`{i}.` {acc['email']} (Ник: `{acc['nickname']}`)\n"

    text += (
        "\nОтправьте в ответ номер аккаунта, который вы хотите удалить.\n"
        "**Пример:** `1` (удалит первый аккаунт в списке)."
    )

    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("◀ Отмена", callback_data="user_cabinet")
    ]])
    await callback.message.edit_text(text, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)
    await callback.answer()
    set_setting(f"delete_user_{user_id}", "1")


# ─── USER EDIT OWN ACCOUNT ───

async def prompt_edit_my_account(client: Client, callback: CallbackQuery):
    """Let user edit their own accounts (password/nickname)"""
    user_id = callback.from_user.id
    accounts = [a for a in get_all_accounts() if a.get("owner_tg_id") == user_id]

    if not accounts:
        await callback.answer("У вас нет аккаунтов", show_alert=True)
        return

    text = "✏️ **Редактировать мои данные**\n\n"
    for i, acc in enumerate(accounts, 1):
        text += f"`{i}.` {acc['email']} — ник: `{acc['nickname'] or 'нет'}`\n"

    text += (
        "\n**Формат:** `НОМЕР_АККА:ЧТО:ЗНАЧЕНИЕ`\n\n"
        "**Где ЧТО:**\n"
        "• `1` — пароль от MMOTOP\n"
        "• `2` — ник персонажа в игре\n"
        "• `3` — всё (пароль:ник)\n"
        "• `4` — личный прокси\n\n"
        "**Примеры:**\n"
        "• `1:2:SuperPlayer` — сменит ник у 1-го аккаунта\n"
        "• `1:4:socks5://user:pass@1.2.3.4:1080` — привяжет личный прокси\n"
        "• `1:4:delete` — сбросит прокси (будет использовать бесплатные прокси бота)"
    )

    await callback.message.edit_text(
        text,
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("◀ Отмена", callback_data="user_cabinet")
        ]]),
        parse_mode=ParseMode.MARKDOWN
    )
    await callback.answer()
    set_setting(f"edit_user_{user_id}", "1")


async def handle_user_edit_account(client: Client, message: Message, user_id: int, text: str):
    """Handle user edit: `1:пароль:newpass` or `1:ник:NewNick` or `1:всё:newpass:NewNick`"""
    from db.models import get_db

    # Check if the message is a list of proxies (or a single proxy text without number prefix)
    from utils.proxy import parse_proxy
    lines = [line.strip() for line in text.split('\n') if line.strip()]
    parsed_proxies = []
    for line in lines:
        parsed = parse_proxy(line)
        if parsed:
            parsed_proxies.append(parsed["str"])

    is_proxy_list = False
    if parsed_proxies:
        first_line_parts = lines[0].split(':')
        if not (len(first_line_parts) >= 2 and first_line_parts[0].strip().isdigit() and len(first_line_parts[0].strip()) <= 3):
            is_proxy_list = True

    if is_proxy_list:
        user_accounts = [a for a in get_all_accounts() if a.get("owner_tg_id") == user_id]
        if not user_accounts:
            await message.reply(
                "❌ **У вас нет привязанных аккаунтов**, чтобы назначить личные прокси.",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("🏠 В личный кабинет", callback_data="user_cabinet")]
                ]),
                parse_mode=ParseMode.MARKDOWN
            )
            return

        from utils.proxy import assign_proxy_to_account
        assigned_count = 0
        for idx, p_str in enumerate(parsed_proxies):
            if idx < len(user_accounts):
                acc = user_accounts[idx]
                assign_proxy_to_account(acc["id"], p_str)
                assigned_count += 1

        reply_msg = (
            f"🔌 **Пакетный импорт личных прокси завершен**\n\n"
            f"✅ Успешно привязано прокси: `{assigned_count}` (к `{assigned_count}` из `{len(user_accounts)}` ваших аккаунтов).\n"
        )
        if len(parsed_proxies) > assigned_count:
            unused = len(parsed_proxies) - assigned_count
            reply_msg += f"⚠️ `{unused}` прокси остались неиспользованными, так как у вас всего `{len(user_accounts)}` аккаунтов.\n"

        await message.reply(
            reply_msg,
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("👤 В личный кабинет", callback_data="user_cabinet")]
            ]),
            parse_mode=ParseMode.MARKDOWN
        )
        return

    if ":" not in text:
        await message.reply(
            "❌ **Нужно так:** `НОМЕР:ЧТО:ЗНАЧЕНИЕ`\n"
            "Пример: `1:2:SuperPlayer`",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("✏️ Попробовать снова", callback_data="edit_my_account")],
                [InlineKeyboardButton("◀ В личный кабинет", callback_data="user_cabinet")]
            ]),
            parse_mode=ParseMode.MARKDOWN
        )
        return

    parts_temp = text.strip().split(":", 2)  # max 3 parts: index, field, value
    user_accounts = [a for a in get_all_accounts() if a.get("owner_tg_id") == user_id]

    try:
        num = int(parts_temp[0].strip())
    except ValueError:
        await message.reply(
            "❌ **Номер должен быть числом.**\n"
            "Пример: `1:2:SuperPlayer`",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("✏️ Попробовать снова", callback_data="edit_my_account")],
                [InlineKeyboardButton("◀ В личный кабинет", callback_data="user_cabinet")]
            ]),
            parse_mode=ParseMode.MARKDOWN
        )
        return

    if not (1 <= num <= len(user_accounts)):
        await message.reply(
            f"❌ **Неверный номер.** У тебя аккаунтов: `{len(user_accounts)}`\n"
            f"Пример: `1:2:SuperPlayer`",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("✏️ Попробовать снова", callback_data="edit_my_account")],
                [InlineKeyboardButton("◀ В личный кабинет", callback_data="user_cabinet")]
            ]),
            parse_mode=ParseMode.MARKDOWN
        )
        return

    acc = user_accounts[num - 1]

    if len(parts_temp) < 3:
        await message.reply(
            "❌ **Мало данных.** Напиши что менять и новое значение.\n"
            "Пример: `1:2:SuperPlayer`",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("✏️ Попробовать снова", callback_data="edit_my_account")],
                [InlineKeyboardButton("◀ В личный кабинет", callback_data="user_cabinet")]
            ]),
            parse_mode=ParseMode.MARKDOWN
        )
        return

    field = parts_temp[1].strip().lower()
    remainder = parts_temp[2].strip()
    
    if field in ("3", "всё", "все", "both", "all"):
        subparts = remainder.split(":", 1)
        new_value = subparts[0].strip() if len(subparts) > 0 else ""
        new_value2 = subparts[1].strip() if len(subparts) > 1 else ""
    else:
        new_value = remainder
        new_value2 = ""

    conn = get_db()
    updates = []
    values = []
    changed = []

    if field in ("1", "пароль", "pass", "password"):
        if new_value:
            from db.models import encrypt_password
            updates.append("password=?")
            values.append(encrypt_password(new_value))
            changed.append("пароль")
    elif field in ("2", "ник", "nick", "nickname", "name"):
        if new_value:
            updates.append("nickname=?")
            values.append(new_value)
            changed.append("ник")
    elif field in ("3", "всё", "все", "both", "all"):
        from db.models import encrypt_password
        if new_value:
            updates.append("password=?")
            values.append(encrypt_password(new_value))
            changed.append("пароль")
        if new_value2:
            updates.append("nickname=?")
            values.append(new_value2)
            changed.append("ник")
        if not new_value and not new_value2:
            # Try parsing as password:nick format
            if len(parts_temp) > 2 and parts_temp[2].strip():
                subparts_temp = parts_temp[2].split(":", 1)
                p_val = subparts_temp[0].strip() if len(subparts_temp) > 0 else ""
                n_val = subparts_temp[1].strip() if len(subparts_temp) > 1 else ""
                if p_val:
                    updates.append("password=?")
                    values.append(encrypt_password(p_val))
                    changed.append("пароль")
                if n_val:
                    updates.append("nickname=?")
                    values.append(n_val)
                    changed.append("ник")
    elif field in ("4", "прокси", "proxy"):
        if new_value.strip().lower() in ("delete", "none", "clear", "сброс", "удалить"):
            updates.append("proxy=?")
            values.append(None)
            changed.append("прокси сброшен (используются бесплатные)")
        else:
            from utils.proxy import parse_proxy
            parsed = parse_proxy(new_value)
            if not parsed:
                await message.reply(
                    "❌ **Неверный формат прокси.**\n"
                    "Примеры правильных форматов:\n"
                    "• `http://user:pass@ip:port`\n"
                    "• `socks5://user:pass@ip:port`\n"
                    "• `ip:port`\n\n"
                    "Если хотите сбросить и использовать бесплатные, введите: `delete`",
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("✏️ Попробовать снова", callback_data="edit_my_account")],
                        [InlineKeyboardButton("◀ В личный кабинет", callback_data="user_cabinet")]
                    ]),
                    parse_mode=ParseMode.MARKDOWN
                )
                return
            updates.append("proxy=?")
            values.append(parsed["str"])
            changed.append(f"привязан личный прокси `{parsed['str'][:30]}...`")
    else:
        await message.reply(
            f"❌ **Неизвестное поле:** `{field}`\n"
            "Доступно:\n"
            "• `1` — пароль от MMOTOP\n"
            "• `2` — ник персонажа\n"
            "• `3` — всё\n"
            "• `4` — личный прокси\n\n"
            "Пример: `1:2:SuperPlayer` или `1:4:delete`",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("✏️ Попробовать снова", callback_data="edit_my_account")],
                [InlineKeyboardButton("◀ В личный кабинет", callback_data="user_cabinet")]
            ]),
            parse_mode=ParseMode.MARKDOWN
        )
        return

    if not updates:
        await message.reply(
            "❌ **Нет данных для изменения.**\n"
            "Пример: `1:2:SuperPlayer`",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("✏️ Попробовать снова", callback_data="edit_my_account")],
                [InlineKeyboardButton("◀ В личный кабинет", callback_data="user_cabinet")]
            ]),
            parse_mode=ParseMode.MARKDOWN
        )
        return

    values.append(acc["id"])
    conn.execute(
        f"UPDATE accounts SET {', '.join(updates)} WHERE id=?",
        values
    )
    conn.commit()

    add_log(acc["id"], "user_edited", f"Пользователь изменил: {', '.join(changed)}")

    await message.reply(
        f"✏️ **Данные обновлены**\n"
        f"Аккаунт: `{acc['email']}`\n"
        f"Изменено: `{' + '.join(changed)}`",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("👤 В личный кабинет", callback_data="user_cabinet")
        ]]),
        parse_mode=ParseMode.MARKDOWN
    )


# ─── ADMIN PANEL ───

async def show_admin_panel(client: Client, callback: CallbackQuery):
    stats = get_today_stats()
    global voting_in_progress

    vote_time = get_setting("daily_vote_time", "01:00")

    text = (
        f"⚡ **Панель Администратора MMOVote**\n\n"
        f"📈 **Статистика системы:**\n"
        f"├ 👥 Всего аккаунтов: `{stats['total']}` (Активно: `{stats['active']}`)\n"
        f"├ 🗳 Успешных голосов сегодня: `{stats['votes_today']}`\n"
        f"├ 🔁 Попыток сегодня: `{stats.get('attempts_today', stats['votes_today'])}`\n"
        f"├ ℹ️ Уже голосовал: `{stats.get('already_voted', 0)}`\n"
        f"├ ✔️ Подтверждено голосов: `{stats['confirmed']}`\n"
        f"└ ❌ Ошибок сегодня: `{stats['errors']}`\n\n"
        f"⚙️ **Режим работы:**\n"
        f"├ 🚦 Статус: {'🔴 Идёт голосование...' if voting_in_progress else '🟢 В режиме ожидания'}\n"
        f"└ ⏰ Автоголосование: `{vote_time}` MSK"
    )

    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("▶ Запустить" if not voting_in_progress else "⏹ Остановить",
                              callback_data="start_voting" if not voting_in_progress else "stop_voting")],
        [InlineKeyboardButton("👥 Пользователи", callback_data="admin_users"),
         InlineKeyboardButton("📋 Аккаунты", callback_data="admin_accounts"),
         InlineKeyboardButton("🔌 Прокси", callback_data="admin_proxies")],
        [InlineKeyboardButton("📊 Отчет", callback_data="weekly_report"),
         InlineKeyboardButton("📝 Логи", callback_data="show_logs")],
        [InlineKeyboardButton("➕ Добавить аккаунт", callback_data="add_account"),
         InlineKeyboardButton("➕ Добавить прокси", callback_data="add_proxy")],
        [InlineKeyboardButton("⏰ Настройки времени", callback_data="admin_time_settings"),
         InlineKeyboardButton("🔄 Обновить бота", callback_data="update_bot")],
        [InlineKeyboardButton("◀ Назад в меню", callback_data="back_main")],
    ])

    await callback.message.edit_text(text, reply_markup=keyboard,
                                      parse_mode=ParseMode.MARKDOWN)
    await callback.answer()


async def show_time_settings(client: Client, callback: CallbackQuery):
    vote_time_str = get_setting("daily_vote_time", "01:00")
    try:
        parts = vote_time_str.split(":")
        vote_hour = int(parts[0])
        vote_minute = int(parts[1])
    except Exception:
        vote_hour, vote_minute = 1, 0

    pre_hour = vote_hour
    pre_minute = vote_minute - 30
    if pre_minute < 0:
        pre_minute += 60
        pre_hour -= 1
        if pre_hour < 0:
            pre_hour += 24

    cleanup_hour = (vote_hour + 1) % 24

    text = (
        f"⚙️ **Настройки времени автоголосования**\n\n"
        f"Вся работа планировщика привязана к **Московскому времени (MSK, UTC+3)**.\n\n"
        f"⏰ **Текущее расписание:**\n"
        f"├ 🔍 Проверка прокси: `{pre_hour:02d}:{pre_minute:02d}` MSK\n"
        f"├ 🗳 Начало голосования: `{vote_hour:02d}:{vote_minute:02d}` MSK\n"
        f"└ 🧹 Очистка скриншотов: `{cleanup_hour:02d}:{vote_minute:02d}` MSK\n\n"
        f"Нажмите кнопку ниже, чтобы изменить время начала голосования. "
        f"Время проверки прокси (за 30 минут до) и очистки (через 1 час после) "
        f"пересчитаются автоматически."
    )

    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("✏️ Изменить время", callback_data="edit_vote_time"),
         InlineKeyboardButton("♻️ Перезапустить бота", callback_data="restart_bot")],
        [InlineKeyboardButton("◀ Назад в админку", callback_data="admin_panel")]
    ])

    await callback.message.edit_text(text, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)
    await callback.answer()


async def prompt_edit_vote_time(client: Client, callback: CallbackQuery):
    set_pending_state("edit_vote_time_pending", callback.from_user.id, "1")
    
    text = (
        f"✏️ **Изменение времени автоголосования**\n\n"
        f"Введите новое время начала голосования в формате `ЧЧ:ММ` (по Московскому времени, 24-часовой формат).\n"
        f"Пример: `01:30`, `14:00`, `23:45`.\n\n"
        f"Или вернитесь назад, если передумали."
    )

    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("◀ Отмена", callback_data="admin_time_settings")]
    ])

    await callback.message.edit_text(text, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)
    await callback.answer()


async def show_admin_accounts(client: Client, callback: CallbackQuery):
    accounts = get_all_accounts()
    if not accounts:
        await callback.message.edit_text(
            "📋 **Аккаунты**\n\nАккаунтов пока нет.",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("➕ Добавить", callback_data="add_account")
            ], [
                InlineKeyboardButton("◀ Назад", callback_data="admin_panel")
            ]]),
            parse_mode=ParseMode.MARKDOWN
        )
        await callback.answer()
        return

    text = f"📋 **Все аккаунты:** `{len(accounts)}`\n\n"
    for acc in accounts:
        text += make_account_text(acc)

    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ Добавить", callback_data="add_account"),
         InlineKeyboardButton("🗑 Удалить", callback_data="delete_account")],
        [InlineKeyboardButton("✏️ Редактировать", callback_data="edit_account")],
        [InlineKeyboardButton("🔍 Проверить голос", callback_data="admin_check_vote_list"),
         InlineKeyboardButton("📸 Скриншот ЛК", callback_data="admin_screenshot_lk_list")],
        [InlineKeyboardButton("🔄 Сбросить ошибки", callback_data="reset_accounts_status"),
         InlineKeyboardButton("🔥 Полный сброс всех", callback_data="force_reset_all_accounts")],
        [InlineKeyboardButton("◀ Назад", callback_data="admin_panel")],
    ])

    await callback.message.edit_text(text[:4000], reply_markup=keyboard,
                                      parse_mode=ParseMode.MARKDOWN)
    await callback.answer()


async def show_admin_proxies(client: Client, callback: CallbackQuery):
    proxies = get_proxies()
    text = "🔌 **Управление прокси MMOVote**\n\n"

    if proxies:
        working = [p for p in proxies if p["status"] == "working"]
        failed = [p for p in proxies if p["status"] == "failed"]
        untested = [p for p in proxies if p["status"] == "untested"]

        text += f"📈 **Статистика прокси:**\n"
        text += f"├ Всего: `{len(proxies)}`\n"
        text += f"├ ✅ Работает: `{len(working)}`\n"
        text += f"├ ❌ Не работает: `{len(failed)}`\n"
        text += f"└ ❓ Не проверено: `{len(untested)}`\n\n"
    else:
        text += "❌ В базе данных пока нет прокси.\n\n"

    text += (
        "📋 **Форматы добавления (каждый с новой строки):**\n"
        "• `http://user:pass@host:port`\n"
        "• `socks5://user:pass@host:port`\n"
        "• `host:port` (без схемы)\n\n"
        "Вы можете привязать прокси к конкретному аккаунту в разделе «📋 Аккаунты»."
    )

    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ Добавить прокси", callback_data="add_proxy"),
         InlineKeyboardButton("🌍 Спарсить бесплатные", callback_data="prompt_scrape_sources")],
        [InlineKeyboardButton("🔄 Проверить новые/сбои", callback_data="check_new_proxies"),
         InlineKeyboardButton("🔄 Перепроверить рабочие", callback_data="check_working_proxies")],
        [InlineKeyboardButton("🗑 Удалить нерабочие", callback_data="delete_failed_proxies"),
         InlineKeyboardButton("🗑 Удалить все", callback_data="delete_all_proxies")],
        [InlineKeyboardButton("◀ Назад в меню", callback_data="admin_panel")],
    ])

    await callback.message.edit_text(text[:4000], reply_markup=keyboard,
                                      parse_mode=ParseMode.MARKDOWN)
    await callback.answer()


# ─── PROXY MANAGEMENT ───

async def prompt_scrape_sources(client: Client, callback: CallbackQuery):
    """Show options for scraping proxies"""
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("🌍 Geonode & others", callback_data="scrape_src_geonode")],
        [InlineKeyboardButton("🌍 GoLogin (geoxy.io)", callback_data="scrape_src_gologin")],
        [InlineKeyboardButton("🔥 Спарсить всё (All)", callback_data="scrape_src_all")],
        [InlineKeyboardButton("◀ Назад в прокси", callback_data="admin_proxies")],
    ])
    await callback.message.edit_text(
        "🌍 **Выбор источника для сбора прокси**\n\n"
        "Выберите, с какого ресурса вы хотите собрать бесплатные прокси:\n\n"
        "1. **Geonode & others**: сбор с Geonode, TheSpeedX и ProxyScrape.\n"
        "2. **GoLogin (geoxy.io)**: сбор с бесплатного пула GoLogin (socks5/elite).\n"
        "3. **Спарсить всё**: сбор со всех доступных источников одновременно.",
        reply_markup=keyboard,
        parse_mode=ParseMode.MARKDOWN
    )
    await callback.answer()


async def handle_scrape_proxies_by_src(client: Client, callback: CallbackQuery):
    """Scrape free proxies from selected source"""
    source = callback.data.split("_")[-1]  # geonode, gologin, all
    
    source_names = {
        "geonode": "Geonode и другие источники",
        "gologin": "GoLogin (geoxy.io)",
        "all": "все источники (Geonode + GoLogin)"
    }
    
    await callback.message.edit_text(
        f"🌍 **Сбор бесплатных прокси...**\n\n"
        f"Идет парсинг: {source_names.get(source, source)}...",
        parse_mode=ParseMode.MARKDOWN
    )
    await callback.answer()

    from utils.proxy import scrape_geonode_proxies, scrape_gologin_proxies, import_proxies_from_text
    
    proxies = []
    if source == "geonode":
        proxies = scrape_geonode_proxies()
    elif source == "gologin":
        proxies = scrape_gologin_proxies()
    elif source == "all":
        proxies_geonode = scrape_geonode_proxies()
        proxies_gologin = scrape_gologin_proxies()
        proxies = list(set(proxies_geonode + proxies_gologin))

    if proxies:
        text = "\n".join(proxies)
        added, failed = import_proxies_from_text(text)
        await callback.message.edit_text(
            f"🌍 **Сбор завершен!**\n\n"
            f"📍 Источник: *{source_names.get(source, source)}*\n"
            f"✅ Найдено и добавлено: `{added}` прокси\n"
            f"❌ Ошибок/дубликатов: `{failed}`\n\n"
            f"Теперь проверь их статус в 🔌 Прокси",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("🔌 К прокси", callback_data="admin_proxies")
            ], [
                InlineKeyboardButton("◀ Назад в прокси", callback_data="admin_proxies")
            ]]),
            parse_mode=ParseMode.MARKDOWN
        )
    else:
        await callback.message.edit_text(
            f"❌ **Не удалось получить прокси.**\n"
            f"Источник: {source_names.get(source, source)}\n\n"
            f"Попробуй еще раз или добавь вручную через «➕ Добавить прокси»",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("◀ Назад к выбору", callback_data="prompt_scrape_sources")
            ], [
                InlineKeyboardButton("🔌 К прокси", callback_data="admin_proxies")
            ]]),
            parse_mode=ParseMode.MARKDOWN
        )


async def handle_scrape_proxies(client: Client, callback: CallbackQuery):
    """Fallback handler for backward compatibility"""
    callback.data = "scrape_src_geonode"
    await handle_scrape_proxies_by_src(client, callback)


async def handle_check_all_proxies(client: Client, callback: CallbackQuery):
    """Test proxies concurrently with live progress updates"""
    data = callback.data
    if data == "check_working_proxies":
        proxies = get_proxies("working")
        proxy_type_label = "рабочих"
    else:  # check_new_proxies or check_all_proxies
        proxies = get_proxies("untested") + get_proxies("failed")
        proxy_type_label = "непроверенных/нерабочих"

    if not proxies:
        await callback.message.edit_text(
            f"🔌 **Нет прокси для проверки.**\nВсе прокси с типом «{proxy_type_label}» отсутствуют или уже проверены.",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("🔌 К прокси", callback_data="admin_proxies")
            ]]),
            parse_mode=ParseMode.MARKDOWN
        )
        return

    await callback.message.edit_text(
        "🔄 **Подготовка к многопоточной проверке...**",
        parse_mode=ParseMode.MARKDOWN
    )
    await callback.answer()

    import concurrent.futures
    from utils.proxy import check_proxy_http_bin

    total = len(proxies)
    tested = 0
    working = 0
    failed = 0

    def check_and_update(p):
        from db.models import delete_proxy
        # Limit timeout to 5s to keep it snappy
        is_ok, ms, ip, _proto = check_proxy_http_bin(p["proxy"], timeout=5)
        if is_ok:
            update_proxy_status(p["id"], "working", ms)
        else:
            delete_proxy(p["id"])
        return is_ok

    loop = asyncio.get_running_loop()
    last_update = time.time()

    # Use max 15 threads to run checks concurrently
    with concurrent.futures.ThreadPoolExecutor(max_workers=15) as executor:
        tasks = [
            loop.run_in_executor(executor, check_and_update, p)
            for p in proxies
        ]
        
        # Process as they complete to show live progress
        for future in asyncio.as_completed(tasks):
            is_ok = await future
            tested += 1
            if is_ok:
                working += 1
            else:
                failed += 1

            # Update every 2 seconds or on the very last item to prevent Telegram rate limit (FloodWait)
            now = time.time()
            if now - last_update >= 2.0 or tested == total:
                last_update = now
                percent = int((tested / total) * 100)
                bar_length = 10
                filled_length = int(bar_length * tested // total)
                bar = "█" * filled_length + "░" * (bar_length - filled_length)

                try:
                    await callback.message.edit_text(
                        f"🔄 **Проверка прокси в реальном времени...**\n\n"
                        f"📊 **Прогресс:** `[{bar}] {percent}%`\n"
                        f"├ Проверено: `{tested} / {total}`\n"
                        f"├ ✅ Рабочие: `{working}`\n"
                        f"└ ❌ Нерабочие: `{failed}`\n\n"
                        f"⚡ *Проверка идет в 15 потоков одновременно.*",
                        parse_mode=ParseMode.MARKDOWN
                    )
                except Exception:
                    pass

    # Final result message with buttons
    await callback.message.edit_text(
        f"🔄 **Проверка прокси завершена!**\n\n"
        f"📋 Всего проверено: `{total}`\n"
        f"✅ Успешно работают: `{working}`\n"
        f"❌ Не ответили: `{failed}`",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("🔌 К прокси", callback_data="admin_proxies")
        ], [
            InlineKeyboardButton("◀ Назад", callback_data="admin_panel")
        ]]),
        parse_mode=ParseMode.MARKDOWN
    )


async def handle_delete_failed_proxies(client: Client, callback: CallbackQuery):
    """Delete all proxies with 'failed' status"""
    delete_failed_proxies()
    await callback.answer("🗑 Все нерабочие прокси удалены", show_alert=True)
    await show_admin_proxies(client, callback)


async def handle_delete_all_proxies(client: Client, callback: CallbackQuery):
    """Delete all proxies from database"""
    delete_all_proxies()
    await callback.answer("🗑 Все прокси удалены из базы", show_alert=True)
    await show_admin_proxies(client, callback)


async def handle_reset_accounts_status(client: Client, callback: CallbackQuery):
    """Reset status of all accounts back to active"""
    from db.models import reset_all_account_statuses
    reset_all_account_statuses()
    await callback.answer("🔄 Все статусы сброшены на Активный", show_alert=True)
    await show_admin_accounts(client, callback)


async def handle_force_reset_all_accounts(client: Client, callback: CallbackQuery):
    """Forcefully reset all accounts back to active and clear voting history for today"""
    from db.models import force_reset_all_accounts
    force_reset_all_accounts()
    await callback.answer("🔥 Все аккаунты сброшены: задержки очищены, можно голосовать заново", show_alert=True)
    await show_admin_accounts(client, callback)


# ─── DELETE ACCOUNT ───

async def prompt_delete_account(client: Client, callback: CallbackQuery):
    accounts = get_all_accounts()
    if not accounts:
        await callback.answer("Нет аккаунтов для удаления", show_alert=True)
        return

    text = "🗑 **Удаление аккаунта**\n\nНапиши номер аккаунта для удаления:\n\n"
    for i, acc in enumerate(accounts, 1):
        text += f"`{i}.` {acc['email']} — {acc['nickname'] or 'без ника'}\n"

    text += "\nПример: `3`"

    await callback.message.edit_text(
        text,
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("◀ Отмена", callback_data="admin_accounts")
        ]]),
        parse_mode=ParseMode.MARKDOWN
    )
    await callback.answer()
    set_pending_state("delete_account_pending", callback.from_user.id, "1")


async def handle_delete_account_by_number(client: Client, message: Message, num: int):
    accounts = get_all_accounts()
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("📋 К списку аккаунтов", callback_data="admin_accounts")],
        [InlineKeyboardButton("📊 Админ-панель", callback_data="admin_panel")]
    ])
    if 1 <= num <= len(accounts):
        acc = accounts[num - 1]
        delete_account(acc["id"])
        await message.reply(
            f"🗑 **Аккаунт удален**\n`{acc['email']}`",
            reply_markup=keyboard,
            parse_mode=ParseMode.MARKDOWN
        )
    else:
        await message.reply("❌ Неверный номер", reply_markup=keyboard)


# ─── EDIT ACCOUNT ───

async def prompt_edit_account(client: Client, callback: CallbackQuery):
    accounts = get_all_accounts()
    if not accounts:
        await callback.answer("Нет аккаунтов", show_alert=True)
        return

    text = "✏️ **Редактирование аккаунта**\n\n"
    for i, acc in enumerate(accounts, 1):
        text += f"`{i}.` {acc['email']} — ник: `{acc['nickname'] or 'нет'}`\n"

    text += (
        "\n**Формат:** `НОМЕР:ЧТО:ЗНАЧЕНИЕ`\n\n"
        "**Где ЧТО:**\n"
        "• `1` — пароль\n"
        "• `2` — ник\n"
        "• `3` — всё (пароль:ник)\n"
        "\n**Пример:** `2:2:NewNick`"
    )

    await callback.message.edit_text(
        text,
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("◀ Отмена", callback_data="admin_accounts")
        ]]),
        parse_mode=ParseMode.MARKDOWN
    )
    await callback.answer()
    set_pending_state("edit_account_pending", callback.from_user.id, "1")


async def handle_edit_account_by_number(client: Client, message: Message, parts: list):
    """Handle admin edit: `1:пароль:newpass` or `1:ник:NewNick` or `1:всё:pass:ник`"""
    from db.models import get_db
    accounts = get_all_accounts()
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("📋 К списку аккаунтов", callback_data="admin_accounts")],
        [InlineKeyboardButton("📊 Админ-панель", callback_data="admin_panel")]
    ])

    try:
        num = int(parts[0].strip())
    except ValueError:
        await message.reply("❌ Номер должен быть числом. Пример: `2:2:NewNick`",
                            reply_markup=keyboard,
                            parse_mode=ParseMode.MARKDOWN)
        return

    if not (1 <= num <= len(accounts)):
        await message.reply(f"❌ Неверный номер. Всего аккаунтов: `{len(accounts)}`",
                            reply_markup=keyboard,
                            parse_mode=ParseMode.MARKDOWN)
        return

    if len(parts) < 3:
        await message.reply("❌ Мало данных. Формат: `НОМЕР:ЧТО:ЗНАЧЕНИЕ`\nПример: `2:2:NewNick`",
                            reply_markup=keyboard,
                            parse_mode=ParseMode.MARKDOWN)
        return

    acc = accounts[num - 1]
    conn = get_db()

    field = parts[1].strip().lower()
    new_value = parts[2].strip()
    new_value2 = parts[3].strip() if len(parts) > 3 else ""

    updates = []
    values = []
    changed = []

    if field in ("1", "пароль", "pass", "password"):
        if new_value:
            from db.models import encrypt_password
            updates.append("password=?")
            values.append(encrypt_password(new_value))
            changed.append("пароль")
    elif field in ("2", "ник", "nick", "nickname", "name"):
        if new_value:
            updates.append("nickname=?")
            values.append(new_value)
            changed.append("ник")
    elif field in ("3", "всё", "все", "both", "all"):
        from db.models import encrypt_password
        if new_value:
            updates.append("password=?")
            values.append(encrypt_password(new_value))
            changed.append("пароль")
        if new_value2:
            updates.append("nickname=?")
            values.append(new_value2)
            changed.append("ник")
    else:
        await message.reply(
            f"❌ Неизвестное поле: `{field}`\n"
            "Доступно: `1` — пароль, `2` — ник, `3` — всё\n"
            "Пример: `2:2:NewNick`",
            reply_markup=keyboard,
            parse_mode=ParseMode.MARKDOWN
        )
        return

    if not updates:
        await message.reply("❌ Нет данных для изменения. Пример: `2:2:NewNick`",
                            reply_markup=keyboard,
                            parse_mode=ParseMode.MARKDOWN)
        return

    values.append(acc["id"])
    conn.execute(
        f"UPDATE accounts SET {', '.join(updates)} WHERE id=?",
        values
    )
    conn.commit()

    msg_parts = []
    if new_value and field in ("1", "пароль", "pass", "password", "3", "всё", "все", "both", "all"):
        msg_parts.append("пароль")
    if new_value and field in ("2", "ник", "nick", "nickname", "name", "3", "всё", "все", "both", "all"):
        msg_parts.append("ник")
    if new_value2:
        msg_parts.append("ник")
    if not msg_parts:
        msg_parts = changed

    add_log(acc["id"], "account_edited", f"Изменено: {', '.join(msg_parts)}")

    await message.reply(
        f"✏️ **Аккаунт обновлён**\n"
        f"`{acc['email']}`\n"
        f"Изменено: `{' + '.join(msg_parts)}`",
        reply_markup=keyboard,
        parse_mode=ParseMode.MARKDOWN
    )


# ─── ASSIGN PROXY ───

async def prompt_assign_proxy(client: Client, callback: CallbackQuery):
    accounts = get_all_accounts()
    if not accounts:
        await callback.answer("Нет аккаунтов", show_alert=True)
        return

    text = "🔗 **Назначить прокси аккаунту**\n\n"
    text += "Напиши в формате `номер_аккаунта:прокси`\n\n"
    for i, acc in enumerate(accounts, 1):
        proxy = f"прокси: {acc['proxy'][:30]}..." if acc["proxy"] else "без прокси"
        text += f"`{i}.` {acc['email']} — {proxy}\n"

    text += "\nПример: `3:http://user:pass@1.2.3.4:8080`"

    await callback.message.edit_text(
        text,
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("◀ Отмена", callback_data="admin_accounts")
        ]]),
        parse_mode=ParseMode.MARKDOWN
    )
    await callback.answer()
    set_pending_state("assign_proxy_pending", callback.from_user.id, "1")


# ─── VOTING CONTROL ───

async def start_voting(client: Client, callback: CallbackQuery):
    global voting_in_progress, voting_results

    if voting_in_progress or voting_lock.locked():
        await callback.answer("⚠️ Голосование уже запущено!", show_alert=True)
        return

    accounts = get_active_accounts()
    if not accounts:
        await callback.answer("❌ Нет активных аккаунтов для голосования", show_alert=True)
        return

    voting_in_progress = True
    voting_results = []

    await callback.message.edit_text(
        f"▶ **Запуск голосования...**\n"
        f"Аккаунтов: `{len(accounts)}`\n\n"
        f"🔍 **Шаг 1 из 2:** Подготовка и проверка прокси-серверов...\n"
        f"_Пожалуйста, подождите. Бот проверяет текущую базу и сканирует новые прокси (это может занять 1-2 минуты)..._",
        parse_mode=ParseMode.MARKDOWN
    )
    await callback.answer()

    # Run proxy preparation before voting starts
    try:
        from main import pre_vote_proxy_check
        await pre_vote_proxy_check()
    except Exception as pe:
        logger.warning(f"Error during manual start proxy check: {pe}")

    if not voting_in_progress:
        # If the user clicked "Stop" during proxy check
        return

    await callback.message.edit_text(
        f"▶ **Запуск голосования...**\n"
        f"Аккаунтов: `{len(accounts)}`\n\n"
        f"🚀 **Шаг 2 из 2:** Голосование началось!\n"
        f"Бот будет голосовать по очереди с задержкой "
        f"`{config.VOTE_DELAY_MIN}-{config.VOTE_DELAY_MAX}`с.\n"
        f"Результаты придут в личные кабинеты пользователей.",
        parse_mode=ParseMode.MARKDOWN
    )

    asyncio.create_task(run_voting_async(client, callback.message.chat.id, accounts))


async def run_voting_async(client: Client, chat_id: int, accounts: list):
    global voting_in_progress
    await voting_lock.acquire()
    voting_in_progress = True
    try:
        await _run_voting_impl(client, chat_id, accounts)
    finally:
        voting_in_progress = False
        voting_lock.release()


async def _run_voting_impl(client: Client, chat_id: int, accounts: list):
    global voting_in_progress, voting_results

    sem = asyncio.Semaphore(2)

    async def vote_for_account_task(i, account):
        if not voting_in_progress:
            return {"success": False, "error": "Cancelled"}

        # Notify admin with placeholder status
        status_msg = await client.send_message(
            chat_id,
            f"⏳ **Голосование {i+1}/{len(accounts)}:** `{account['email']}`...",
            parse_mode=ParseMode.MARKDOWN
        )

        # Run vote with screenshot
        engine = VoteEngine(server_id=account.get("server_id", ""))
        async with sem:
            result = await asyncio.to_thread(
                engine.run_account,
                email=account["email"],
                password=account["password"],
                nickname=account.get("nickname", ""),
                proxy=account.get("proxy", ""),
                server_id=account.get("server_id", ""),
                take_screenshot=True,
                is_cancelled=lambda: not voting_in_progress
            )

        # Delete the status placeholder message
        try:
            await client.delete_messages(chat_id, status_msg.id)
        except:
            pass

        if result["success"]:
            save_vote_result(account, result, server_id=account.get("server_id", ""))
            already_voted = bool(result.get("already_voted"))

            # Notify the initiator (admin) chat if different from owner's chat
            if chat_id != account.get("owner_tg_id"):
                try:
                    title = "ℹ️ Уже голосовал" if already_voted else "✅ Успех"
                    caption = (
                        f"**Голосование {i+1}/{len(accounts)} — {title}!**\n\n"
                        f"👤 Аккаунт: `{account['email']}`\n"
                        f"🎮 Ник: `{account.get('nickname', '')}`\n"
                        f"🌐 IP: `{result.get('proxy', 'Без прокси')}`"
                    )
                    if result.get("screenshot") and os.path.exists(result["screenshot"]):
                        await client.send_photo(
                            chat_id=chat_id,
                            photo=result["screenshot"],
                            caption=caption,
                            parse_mode=ParseMode.MARKDOWN
                        )
                    else:
                        await client.send_message(
                            chat_id=chat_id,
                            text=caption,
                            parse_mode=ParseMode.MARKDOWN
                        )
                except:
                    pass

            # Notify the account owner (if linked)
            if account.get("owner_tg_id"):
                try:
                    owner_title = "ℹ️ **Аккаунт уже голосовал сегодня**" if already_voted else "✅ **Голос отправлен!**"
                    owner_status = "Повторно засчитывать голос не нужно." if already_voted else "Подтверждение через ~1 час."
                    caption = (
                        f"{owner_title}\n\n"
                        f"Аккаунт: `{account['email']}`\n"
                        f"Ник: `{account.get('nickname', '')}`\n"
                        f"{owner_status}\n"
                        f"Проверить: 👤 Личный кабинет → 🔄 Проверить голоса"
                    )
                    if result.get("screenshot") and os.path.exists(result["screenshot"]):
                        await client.send_photo(
                            chat_id=account["owner_tg_id"],
                            photo=result["screenshot"],
                            caption=caption,
                            parse_mode=ParseMode.MARKDOWN
                        )
                    else:
                        await client.send_message(
                            chat_id=account["owner_tg_id"],
                            text=caption,
                            parse_mode=ParseMode.MARKDOWN
                        )
                except:
                    pass
        else:
            save_vote_result(account, result, server_id=account.get("server_id", ""))

            # Notify the initiator (admin) chat if different from owner's chat
            if chat_id != account.get("owner_tg_id"):
                try:
                    caption = (
                        f"❌ **Голосование {i+1}/{len(accounts)} — Ошибка!**\n\n"
                        f"👤 Аккаунт: `{account['email']}`\n"
                        f"🎮 Ник: `{account.get('nickname', '')}`\n"
                        f"⚠️ Ошибка: `{result.get('error', 'неизвестна')}`"
                    )
                    if result.get("screenshot") and os.path.exists(result["screenshot"]):
                        await client.send_photo(
                            chat_id=chat_id,
                            photo=result["screenshot"],
                            caption=caption,
                            parse_mode=ParseMode.MARKDOWN
                        )
                    else:
                        await client.send_message(
                            chat_id=chat_id,
                            text=caption,
                            parse_mode=ParseMode.MARKDOWN
                        )
                except:
                    pass

            # Notify owner about error
            if account.get("owner_tg_id"):
                try:
                    if result.get("error") == "account_not_activated":
                        keyboard = InlineKeyboardMarkup([[
                            InlineKeyboardButton("✅ Я активировал аккаунт", callback_data=f"activate_acc_{account['id']}")
                        ]])
                        text = (
                            f"⚠️ **Внимание: Аккаунт не активирован на MMOTOP!**\n\n"
                            f"Аккаунт: `{account['email']}`\n"
                            f"Бот зафиксировал перенаправление на страницу `/profile` (это означает, что аккаунт не подтвержден по email/телефону).\n\n"
                            f"**Голосование для этого аккаунта приостановлено.**\n"
                            f"Пожалуйста, зайдите на сайт MMOTOP, подтвердите ваш профиль, а затем нажмите кнопку ниже, чтобы вернуть его в автоголосование."
                        )
                        if result.get("screenshot") and os.path.exists(result["screenshot"]):
                            await client.send_photo(
                                chat_id=account["owner_tg_id"],
                                photo=result["screenshot"],
                                caption=text,
                                reply_markup=keyboard,
                                parse_mode=ParseMode.MARKDOWN
                            )
                        else:
                            await client.send_message(
                                chat_id=account["owner_tg_id"],
                                text=text,
                                reply_markup=keyboard,
                                parse_mode=ParseMode.MARKDOWN
                            )
                    else:
                        text = (
                            f"❌ **Ошибка голосования**\n\n"
                            f"Аккаунт: `{account['email']}`\n"
                            f"Ник: `{account.get('nickname', '')}`\n"
                            f"Ошибка: `{result.get('error', 'неизвестна')}`\n\n"
                            f"Если ошибка повторяется — нажми «⚠️ Отправить алерт» в личном кабинете."
                        )
                        if result.get("screenshot") and os.path.exists(result["screenshot"]):
                            await client.send_photo(
                                chat_id=account["owner_tg_id"],
                                photo=result["screenshot"],
                                caption=text,
                                parse_mode=ParseMode.MARKDOWN
                            )
                        else:
                            await client.send_message(
                                chat_id=account["owner_tg_id"],
                                text=text,
                                parse_mode=ParseMode.MARKDOWN
                            )
                except:
                    pass

        voting_results.append(result)

    # Run all tasks concurrently
    await asyncio.gather(*[vote_for_account_task(i, account) for i, account in enumerate(accounts)])

    voting_in_progress = False

    successful = sum(1 for r in voting_results if r["success"])
    failed = len(voting_results) - successful

    await client.send_message(
        chat_id,
        f"🏁 **Голосование завершено!**\n\n"
        f"✅ Успешно: `{successful}`\n"
        f"❌ Ошибок: `{failed}`\n"
        f"📊 Всего: `{len(voting_results)}`",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("📊 Админ-панель", callback_data="admin_panel")],
            [InlineKeyboardButton("🏠 Главное меню", callback_data="back_main")]
        ]),
        parse_mode=ParseMode.MARKDOWN
    )

    # Notify all users with accounts to check their cabinet
    user_ids = set(a["owner_tg_id"] for a in accounts if a.get("owner_tg_id"))
    for uid in user_ids:
        try:
            await client.send_message(
                uid,
                "📢 **Голосование завершено!**\n\n"
                "Зайди в 👤 Личный кабинет, чтобы проверить статус.",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("👤 Открыть кабинет", callback_data="user_cabinet")
                ]]),
                parse_mode=ParseMode.MARKDOWN
            )
        except:
            pass


async def stop_voting(client: Client, callback: CallbackQuery):
    global voting_in_progress
    if not voting_in_progress:
        await callback.answer("Не запущено", show_alert=True)
        return
    voting_in_progress = False
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("📊 Админ-панель", callback_data="admin_panel")],
        [InlineKeyboardButton("🏠 Главное меню", callback_data="back_main")]
    ])
    await callback.message.edit_text("⏹ **Голосование остановлено**", reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)
    await callback.answer()


async def show_weekly_report(client: Client, callback: CallbackQuery):
    report = get_weekly_report()
    text = "📊 **Отчет за неделю**\n\n"
    if report:
        for day in report:
            text += (
                f"`{day['day']}` — голосов: `{day['votes']}`, "
                f"попыток: `{day.get('attempts', day['votes'])}`, "
                f"уже голосовал: `{day.get('already_voted', 0)}`, "
                f"ошибок: `{day.get('errors', 0)}`\n"
            )
    else:
        text += "Нет данных."
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("◀ Назад", callback_data="admin_panel")
    ]])
    await callback.message.edit_text(text, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)
    await callback.answer()


async def show_logs(client: Client, callback: CallbackQuery):
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("📋 Логи базы данных", callback_data="show_db_logs")],
        [InlineKeyboardButton("📄 Системный файл логов", callback_data="show_file_logs")],
        [InlineKeyboardButton("◀ Назад", callback_data="admin_panel")]
    ])
    await callback.message.edit_text(
        "📝 **Раздел Логов**\n\nВыберите тип логов для просмотра:",
        reply_markup=keyboard,
        parse_mode=ParseMode.MARKDOWN
    )
    await callback.answer()


async def show_db_logs(client: Client, callback: CallbackQuery):
    logs = get_recent_logs(30)
    text = "📝 **Логи базы данных**\n\n"
    if logs:
        for log in logs:
            t = (log["created_at"] or "")[:19]
            text += f"`{t}` [{log['action']}] {log['message'][:100]}\n"
    else:
        text += "Логов нет."
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("◀ Назад", callback_data="show_logs")
    ]])
    await callback.message.edit_text(text[:4000], reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)
    await callback.answer()


async def show_file_logs(client: Client, callback: CallbackQuery):
    text = "📄 **Системные логи (logs/mmovote.log)**\n\n"
    log_path = "logs/mmovote.log"
    
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("🔄 Обновить", callback_data="show_file_logs"),
        InlineKeyboardButton("◀ Назад", callback_data="show_logs")
    ]])
    
    if os.path.exists(log_path):
        try:
            with open(log_path, "r", encoding="utf-8") as f:
                lines = f.readlines()
                last_lines = lines[-30:]
                log_text = "".join(last_lines)
                
                if len(log_text) > 3800:
                    log_text = log_text[-3800:]
                
                text += f"```text\n{log_text}\n```"
        except Exception as e:
            text += f"❌ **Ошибка чтения файла**: `{e}`"
    else:
        text += "❌ **Файл логов не найден** (`logs/mmovote.log` не существует)."
        
    await callback.message.edit_text(text, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)
    await callback.answer()


async def prompt_add_account(client: Client, callback: CallbackQuery):
    await callback.message.edit_text(
        "📝 **Добавление аккаунтов**\n\n"
        "Формат: `почта_mmotop:пароль_mmotop:ЛОГИН_ИЗ_ИГРЫ`\n"
        "Каждый аккаунт с новой строки:\n\n"
        "`player1@mail.ru:pass123:Nick1`\n"
        "`player2@mail.ru:pass456:Nick2`\n\n"
        "Почта и пароль должны быть от аккаунта MMOTOP, а ник — именем персонажа в игре.",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("◀ Отмена", callback_data="admin_panel")
        ]]),
        parse_mode=ParseMode.MARKDOWN
    )
    await callback.answer()


async def prompt_add_proxy(client: Client, callback: CallbackQuery):
    await callback.message.edit_text(
        "🔌 **Добавление прокси**\n\n"
        "Каждый с новой строки:\n"
        "`http://user:pass@1.2.3.4:8080`\n"
        "`socks5://user:pass@5.6.7.8:1080`\n"
        "`1.2.3.4:3128`\n\n"
        "Или просто пришли файл `proxies.txt`.",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("◀ Отмена", callback_data="admin_panel")
        ]]),
        parse_mode=ParseMode.MARKDOWN
    )
    await callback.answer()

async def _clean_shutdown(client: Client):
    """Cleanly stop Pyrogram client, APScheduler, and close SQLite database"""
    logger.info("Initiating clean shutdown...")
    # 1. Stop Pyrogram client
    try:
        await client.stop()
        logger.info("Pyrogram client stopped")
    except Exception as e:
        logger.error(f"Error stopping Pyrogram client: {e}")
        
    # 2. Stop scheduler
    try:
        import main
        if getattr(main, "scheduler", None) and main.scheduler.running:
            main.scheduler.shutdown(wait=False)
            logger.info("Scheduler shutdown")
    except Exception as e:
        logger.error(f"Error shutting down scheduler: {e}")

    # 3. Close SQLite thread-local connections
    try:
        from db.models import _local
        if hasattr(_local, "conn") and _local.conn is not None:
            _local.conn.close()
            _local.conn = None
            logger.info("SQLite database connection closed")
    except Exception as e:
        logger.error(f"Error closing thread-local db: {e}")
        
    await asyncio.sleep(0.5)


async def update_bot_from_github(client: Client, callback: CallbackQuery):
    """Pull from Git repository and auto-restart if new code was pulled"""
    await callback.message.edit_text("🔄 **Обновление бота...**", parse_mode=ParseMode.MARKDOWN)
    await callback.answer()
    
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("◀ Назад", callback_data="admin_panel")
    ]])
    
    try:
        project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        
        # 1. Check if running inside Docker container
        if os.path.exists('/.dockerenv'):
            docker_sock = '/var/run/docker.sock'
            if not os.path.exists(docker_sock):
                text = (
                    "🐳 **Бот запущен в Docker-контейнере**\n\n"
                    "Автоматическое обновление отключено, так как сокет Docker не проброшен в контейнер.\n\n"
                    "**Как включить автообновление:**\n"
                    "Добавьте в ваш `docker-compose.yml` в раздел `volumes` строку:\n"
                    "```yaml\n"
                    "      - /var/run/docker.sock:/var/run/docker.sock\n"
                    "```\n"
                    "Затем перезапустите контейнер. После этого бот сможет обновляться сам прямо отсюда!"
                )
                await callback.message.edit_text(text, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)
                return

            await callback.message.edit_text("🐳 **Обнаружен Docker-сокет. Запуск обновления контейнера...**", parse_mode=ParseMode.MARKDOWN)
            
            try:
                import socket
                import json
                import http.client
                
                class UnixHTTPConnection(http.client.HTTPConnection):
                    def __init__(self, unix_socket_path):
                        super().__init__('localhost')
                        self.unix_socket_path = unix_socket_path
                    def connect(self):
                        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                        self.sock.connect(self.unix_socket_path)

                def docker_api(method, path, body=None):
                    conn = UnixHTTPConnection(docker_sock)
                    headers = {"Content-Type": "application/json"}
                    conn.request(method, path, json.dumps(body) if body else None, headers)
                    resp = conn.getresponse()
                    data = resp.read()
                    conn.close()
                    if resp.status not in (200, 201, 202, 204):
                        raise Exception(f"Docker API {resp.status}: {data.decode(errors='ignore')}")
                    return json.loads(data.decode('utf-8')) if data else None

                # Find hostname (container ID)
                my_id = socket.gethostname()
                my_info = docker_api("GET", f"/containers/{my_id}/json")
                
                # Extract host path
                host_path = None
                for m in my_info.get("Mounts", []):
                    if m.get("Type") == "bind":
                        dest = m.get("Destination", "")
                        source = m.get("Source", "")
                        if dest.startswith("/app"):
                            if dest == "/app":
                                host_path = source
                                break
                            else:
                                host_path = os.path.dirname(source)
                                break
                
                if not host_path:
                    raise Exception("Не удалось определить путь к проекту на хосте из монтирований контейнера")
                
                logger.info(f"Detected host project path: {host_path}")
                
                await callback.message.edit_text(
                    f"🐳 **Обнаружен путь к проекту:** `{host_path}`\n"
                    "🔄 Загрузка Docker-образа для обновления...",
                    parse_mode=ParseMode.MARKDOWN
                )
                
                # Pull docker image (to make sure sibling container can run)
                conn = UnixHTTPConnection(docker_sock)
                conn.request("POST", "/images/create?fromImage=docker&tag=latest")
                resp = conn.getcall = conn.getresponse()
                resp.read()
                conn.close()
                if resp.status != 200:
                    raise Exception(f"Не удалось загрузить образ docker:latest ({resp.status})")
                
                await callback.message.edit_text(
                    f"🐳 **Образ загружен.**\n"
                    "🚀 Запуск процесса обновления на хосте (git pull & rebuild)...",
                    parse_mode=ParseMode.MARKDOWN
                )
                
                # Create sibling container to run update
                create_body = {
                    "Image": "docker:latest",
                    "Cmd": ["sh", "-c", "git stash && git pull && docker compose up -d --build"],
                    "WorkingDir": host_path,
                    "HostConfig": {
                        "Binds": [
                            f"{docker_sock}:{docker_sock}",
                            f"{host_path}:{host_path}"
                        ],
                        "AutoRemove": True
                    }
                }
                
                create_res = docker_api("POST", "/containers/create", create_body)
                sibling_id = create_res["Id"]
                
                # Start sibling
                docker_api("POST", f"/containers/{sibling_id}/start")
                
                # Notify user and save restart info
                await callback.message.edit_text(
                    "♻️ **Процесс обновления запущен!**\n\n"
                    "Бот скачивает файлы и пересобирает контейнер на хосте.\n"
                    "Это займет около 10-30 секунд. Бот перезапустится автоматически.",
                    parse_mode=ParseMode.MARKDOWN
                )
                
                try:
                    restart_info_path = os.path.join(project_root, "restart_info.json")
                    with open(restart_info_path, "w") as rf:
                        json.dump({
                            "chat_id": callback.message.chat.id,
                            "message_id": callback.message.id
                        }, rf)
                except Exception as rex:
                    logger.error(f"Failed to write restart_info: {rex}")
                
                await _clean_shutdown(client)
                os._exit(0)
                
            except Exception as docker_ex:
                logger.error(f"Docker socket update failed: {docker_ex}")
                text = f"❌ **Ошибка обновления через Docker-сокет**:\n`{str(docker_ex)[:200]}`"
                await callback.message.edit_text(text, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)
                return

        # 2. Check if git is initialized
        if not os.path.exists(os.path.join(project_root, ".git")):
            text = "❌ **Ошибка**: Папка проекта не является git-репозиторием.\nПожалуйста, настройте git или склонируйте проект заново."
            await callback.message.edit_text(text, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)
            return

        # 2. Configure auth using GITHUB_TOKEN if available
        if config.GITHUB_TOKEN:
            repo_url = config.GITHUB_REPO
            if repo_url.startswith("https://"):
                url_without_proto = repo_url[8:]
                if "@" in url_without_proto:
                    url_without_proto = url_without_proto.split("@", 1)[1]
                auth_url = f"https://{config.GITHUB_TOKEN}@{url_without_proto}"
                
                subprocess.run(
                    ["git", "remote", "set-url", "origin", auth_url],
                    capture_output=True, timeout=15, cwd=project_root
                )
        
        # 3. Stash any local modifications to prevent conflicts
        subprocess.run(["git", "stash"], capture_output=True, timeout=15, cwd=project_root)

        # 4. Pull latest changes
        result = subprocess.run(
            ["git", "pull"],
            capture_output=True, text=True, timeout=45,
            cwd=project_root
        )
        
        if result.returncode == 0:
            stdout = result.stdout.strip()
            if "Already up to date" in stdout:
                text = "✅ **Уже актуальная версия**\nУ вас установлена последняя версия бота."
                await callback.message.edit_text(text, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)
            else:
                text = (
                    f"✅ **Код успешно обновлён!**\n"
                    f"`{stdout[-200:]}`\n\n"
                    f"♻️ **Перезапуск бота...**"
                )
                await callback.message.edit_text(text, parse_mode=ParseMode.MARKDOWN)
                
                # Save restart information so the bot can edit the message on startup
                import json
                try:
                    restart_info_path = os.path.join(project_root, "restart_info.json")
                    with open(restart_info_path, "w") as rf:
                        json.dump({
                            "chat_id": callback.message.chat.id,
                            "message_id": callback.message.id
                        }, rf)
                except Exception as rex:
                    logger.error(f"Failed to write restart_info: {rex}")

                # Make restart script executable
                restart_script = os.path.join(project_root, "restart.sh")
                subprocess.run(["chmod", "+x", restart_script], capture_output=True, cwd=project_root)
                
                # Fork restart process
                subprocess.Popen(
                    ["bash", restart_script],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    cwd=project_root,
                    start_new_session=True
                )
                await _clean_shutdown(client)
                os._exit(0)
        else:
            text = f"❌ **Ошибка git pull**\n`{result.stderr[-300:]}`"
            await callback.message.edit_text(text, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)
            
    except Exception as e:
        text = f"❌ **Критическая ошибка**: `{str(e)[:200]}`"
        await callback.message.edit_text(text, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)


async def restart_bot(client: Client, callback: CallbackQuery):
    """Directly restart the bot by calling restart.sh without pulling from git"""
    await callback.message.edit_text("♻️ **Перезапуск бота...**", parse_mode=ParseMode.MARKDOWN)
    await callback.answer()
    
    project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    
    # Save restart information so the bot can edit the message on startup
    import json
    try:
        restart_info_path = os.path.join(project_root, "restart_info.json")
        with open(restart_info_path, "w") as rf:
            json.dump({
                "chat_id": callback.message.chat.id,
                "message_id": callback.message.id
            }, rf)
    except Exception as rex:
        logger.error(f"Failed to write restart_info: {rex}")

    if os.name == "nt":
        # Windows restart logic: exit with code 5, telling run.bat to loop and restart
        await _clean_shutdown(client)
        os._exit(5)
    else:
        # Linux/Termux restart logic
        restart_script = os.path.join(project_root, "restart.sh")
        subprocess.run(["chmod", "+x", restart_script], capture_output=True, cwd=project_root)
        subprocess.Popen(
            ["bash", restart_script],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            cwd=project_root,
            start_new_session=True
        )
        await _clean_shutdown(client)
        os._exit(0)


# ─── HELP AND NAV ───

async def show_help(client: Client, callback: CallbackQuery):
    text = (
        "❓ **Помощь**\n\n"
        "**Для пользователей:**\n"
        "1. Отправь боту `почта_mmotop:пароль_mmotop:ЛОГИН_ИЗ_ИГРЫ` чтобы добавить аккаунт\n"
        "2. Бот будет голосовать за тебя каждый день автоматически\n"
        "3. Заходи в 👤 Личный кабинет чтобы проверить статус или настроить личный прокси\n"
        "4. Если возникла проблема — нажми ⚠️ Отправить алерт\n\n"
        "**Команды:**\n"
        "`/start` — Главное меню\n"
        "`/admin` — Админ-панель (только для админов)"
    )
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("◀ Назад", callback_data="back_main")
    ]])
    await callback.message.edit_text(text, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)
    await callback.answer()


async def back_to_main(client: Client, callback: CallbackQuery):
    is_media = (callback.message.photo is not None or callback.message.document is not None or callback.message.video is not None or callback.message.animation is not None)
    if is_media:
        try:
            await callback.message.delete()
        except Exception as e:
            logger.warning(f"Failed to delete media message in back_to_main: {e}")
        await cmd_start(client, callback.message, edit=False)
    else:
        await cmd_start(client, callback.message, edit=True)
    await callback.answer()


# ─── TEXT MESSAGE HANDLER ───

async def handle_text_message(client: Client, message: Message):
    """Handle text — accounts, proxies, alerts, delete, assign proxy"""
    if not message.text or message.text.startswith("/"):
        return

    text = message.text.strip()
    user_id = message.from_user.id

    # Check if user is waiting to upload payment receipt
    plan = get_setting(f"waiting_receipt_{user_id}", "")
    if plan:
        await process_receipt_upload(client, message, user_id, plan, text_content=text)
        return

    # Check if admin is searching for a user
    if await is_admin_user(user_id):
        if get_pending_state("waiting_admin_search_user", user_id) == "1":
            clear_pending_state("waiting_admin_search_user", user_id)
            try:
                target_id = int(text.strip())
                await show_admin_user_detail(client, message, target_id)
            except ValueError:
                await message.reply(
                    "❌ **ID должен быть числом.**",
                    reply_markup=InlineKeyboardMarkup([[
                        InlineKeyboardButton("◀ Назад", callback_data="admin_users")
                    ]]),
                    parse_mode=ParseMode.MARKDOWN
                )
            return

        # Check if admin is setting slot limit for a user
        target_tg_id_str = get_pending_state("waiting_admin_setlimit_user", user_id)
        if target_tg_id_str:
            clear_pending_state("waiting_admin_setlimit_user", user_id)
            try:
                target_tg_id = int(target_tg_id_str)
                limit = int(text.strip())
                if limit < 1:
                    raise ValueError("Лимит должен быть не менее 1")
                
                from db.models import get_db
                conn = get_db()
                conn.execute("UPDATE users SET account_limit=? WHERE tg_id=?", (limit, target_tg_id))
                conn.commit()
                
                await message.reply(
                    f"✅ **Лимит слотов успешно обновлен!**\n"
                    f"Пользователю `{target_tg_id}` установлен лимит `{limit}` аккаунтов.",
                    reply_markup=InlineKeyboardMarkup([[
                        InlineKeyboardButton("◀ К пользователю", callback_data=f"adm_usr_det_{target_tg_id}")
                    ]]),
                    parse_mode=ParseMode.MARKDOWN
                )
            except ValueError as ve:
                await message.reply(f"❌ **Ошибка**: лимит должен быть положительным целым числом. {ve}")
            return

        # Check if admin is manually adding accounts for a user
        target_tg_id_str = get_pending_state("waiting_admin_add_account", user_id)
        if target_tg_id_str:
            clear_pending_state("waiting_admin_add_account", user_id)
            try:
                target_tg_id = int(target_tg_id_str)
                added = 0
                errors = []
                for line in text.strip().split('\n'):
                    parts = line.strip().split(':')
                    if len(parts) >= 2 and "@" in parts[0]:
                        email = parts[0].strip()
                        password = parts[1].strip()
                        nickname = ':'.join(parts[2:]).strip() if len(parts) > 2 else ""
                        
                        # Register first registrar
                        check_trial_abuse("email", email, target_tg_id)
                        if nickname:
                            check_trial_abuse("nickname", nickname, target_tg_id)
                        
                        try:
                            add_account(email, password, nickname, owner_tg_id=target_tg_id)
                            added += 1
                        except Exception as e:
                            errors.append(f"{email}: {e}")
                    else:
                        errors.append(f"{line[:40]}: неверный формат")
                
                msg = f"✅ Добавлено аккаунтов пользователю `{target_tg_id}`: `{added}`\n"
                if errors:
                    msg += f"❌ Ошибок: `{len(errors)}`\n" + "\n".join(f"`{e}`" for e in errors[:5])
                
                await message.reply(
                    msg,
                    reply_markup=InlineKeyboardMarkup([[
                        InlineKeyboardButton("◀ Назад к пользователю", callback_data=f"adm_usr_det_{target_tg_id}")
                    ]]),
                    parse_mode=ParseMode.MARKDOWN
                )
            except Exception as ex:
                await message.reply(f"❌ Ошибка добавления: {ex}")
            return

    # Check if admin is editing vote time
    if await is_admin_user(user_id):
        time_pending = get_pending_state("edit_vote_time_pending", user_id)
        if time_pending == "1":
            clear_pending_state("edit_vote_time_pending", user_id)
            
            import re
            keyboard = InlineKeyboardMarkup([
                [InlineKeyboardButton("⚙️ Настройки времени", callback_data="admin_time_settings")],
                [InlineKeyboardButton("📊 Админ-панель", callback_data="admin_panel")]
            ])
            
            match = re.match(r"^(\d{1,2}):(\d{2})$", text)
            if not match:
                await message.reply(
                    "❌ **Неверный формат времени.** Напишите время в формате `ЧЧ:ММ` (например: `01:30` или `22:00`).",
                    reply_markup=keyboard,
                    parse_mode=ParseMode.MARKDOWN
                )
                return
                
            hour = int(match.group(1))
            minute = int(match.group(2))
            
            if not (0 <= hour <= 23 and 0 <= minute <= 59):
                await message.reply(
                    "❌ **Неверное значение времени.** Часы должны быть от 0 до 23, минуты от 0 до 59.",
                    reply_markup=keyboard,
                    parse_mode=ParseMode.MARKDOWN
                )
                return
                
            formatted_time = f"{hour:02d}:{minute:02d}"
            set_setting("daily_vote_time", formatted_time)
            
            # Reschedule jobs
            success = False
            try:
                import sys
                main_mod = sys.modules.get('__main__')
                if main_mod and hasattr(main_mod, 'reschedule_voting_jobs'):
                    success = main_mod.reschedule_voting_jobs()
                else:
                    from main import reschedule_voting_jobs
                    success = reschedule_voting_jobs()
            except Exception as e:
                logger.error(f"Error calling reschedule: {e}")
            
            if success:
                await message.reply(
                    f"✅ **Время автоголосования успешно изменено на `{formatted_time}` MSK**\n"
                    f"Все задачи планировщика успешно перераспределены.",
                    reply_markup=keyboard,
                    parse_mode=ParseMode.MARKDOWN
                )
            else:
                err_keyboard = InlineKeyboardMarkup([
                    [InlineKeyboardButton("♻️ Перезапустить бота", callback_data="restart_bot")],
                    [InlineKeyboardButton("⚙️ Настройки времени", callback_data="admin_time_settings")],
                    [InlineKeyboardButton("📊 Админ-панель", callback_data="admin_panel")]
                ])
                await message.reply(
                    f"✅ **Время автоголосования сохранено как `{formatted_time}` MSK**, "
                    f"но при перепланировании задач произошла ошибка. Расписание обновится после перезапуска бота.",
                    reply_markup=err_keyboard,
                    parse_mode=ParseMode.MARKDOWN
                )
            return

    # Check if user is sending an alert
    alert_status = get_setting(f"alert_{user_id}", "")
    if alert_status == "waiting":
        await handle_alert_message(client, message)
        return
    # Check if user is editing their own accounts
    edit_status = get_setting(f"edit_user_{user_id}", "")
    if edit_status == "1":
        # Check if it looks like adding a new account (email:password)
        first_line = text.split('\n')[0].strip()
        parts = first_line.split(':')
        is_add_account = (
            len(parts) >= 2
            and "@" in parts[0]
            and not any(parts[0].lower().startswith(p) for p in ["http", "https", "socks4", "socks5"])
        )
        if is_add_account:
            set_setting(f"edit_user_{user_id}", "")
            # Fall through to account addition
        else:
            set_setting(f"edit_user_{user_id}", "")
            await handle_user_edit_account(client, message, user_id, text)
            return

    # Check if user is deleting their own account
    del_status = get_setting(f"delete_user_{user_id}", "")
    if del_status == "1":
        set_setting(f"delete_user_{user_id}", "")
        # If it looks like adding a new account (contains @ and :), bypass delete and clear state
        if "@" in text and ":" in text:
            # Fall through to account addition
            pass
        else:
            try:
                num = int(text.strip())
                user_accounts = [a for a in get_all_accounts() if a.get("owner_tg_id") == user_id]
                if 1 <= num <= len(user_accounts):
                    acc = user_accounts[num - 1]
                    delete_account(acc["id"])
                    await message.reply(
                        f"🗑 **Ваш аккаунт успешно удален**\n`{acc['email']}`",
                        reply_markup=InlineKeyboardMarkup([[
                            InlineKeyboardButton("👤 В личный кабинет", callback_data="user_cabinet")
                        ]]),
                        parse_mode=ParseMode.MARKDOWN
                    )
                else:
                    await message.reply(
                        "❌ **Неверный номер.** У вас нет аккаунта под таким номером.",
                        reply_markup=InlineKeyboardMarkup([[
                            InlineKeyboardButton("👤 В личный кабинет", callback_data="user_cabinet")
                        ]]),
                        parse_mode=ParseMode.MARKDOWN
                    )
            except ValueError:
                await message.reply(
                    "❌ **Номер должен быть числом.** Напишите просто число, например `1`.",
                    reply_markup=InlineKeyboardMarkup([[
                        InlineKeyboardButton("👤 В личный кабинет", callback_data="user_cabinet")
                    ]]),
                    parse_mode=ParseMode.MARKDOWN
                )
            return

    # Check if admin is deleting an account
    if await is_admin_user(user_id):
        delete_pending = get_pending_state("delete_account_pending", user_id)
        if delete_pending == "1":
            clear_pending_state("delete_account_pending", user_id)
            try:
                num = int(text.strip())
                await handle_delete_account_by_number(client, message, num)
            except ValueError:
                keyboard = InlineKeyboardMarkup([
                    [InlineKeyboardButton("📋 К списку аккаунтов", callback_data="admin_accounts")],
                    [InlineKeyboardButton("📊 Админ-панель", callback_data="admin_panel")]
                ])
                await message.reply("❌ Напиши просто номер, например: `3`",
                                    reply_markup=keyboard,
                                    parse_mode=ParseMode.MARKDOWN)
            return

        # Check if admin is editing an account
        edit_pending = get_pending_state("edit_account_pending", user_id)
        if edit_pending == "1" and ":" in text:
            clear_pending_state("edit_account_pending", user_id)
            parts = text.strip().split(":", 2)  # max 3 parts: num:pass:nick
            await handle_edit_account_by_number(client, message, parts)
            return

        # Check if admin is assigning proxy
        assign_pending = get_pending_state("assign_proxy_pending", user_id)
        if assign_pending == "1" and ":" in text:
            clear_pending_state("assign_proxy_pending", user_id)
            keyboard = InlineKeyboardMarkup([
                [InlineKeyboardButton("📋 К списку аккаунтов", callback_data="admin_accounts")],
                [InlineKeyboardButton("📊 Админ-панель", callback_data="admin_panel")]
            ])
            try:
                parts = text.strip().split(":", 1)
                num = int(parts[0].strip())
                proxy_str = parts[1].strip()
                accounts = get_all_accounts()
                if 1 <= num <= len(accounts):
                    acc = accounts[num - 1]
                    from utils.proxy import assign_proxy_to_account
                    assign_proxy_to_account(acc["id"], proxy_str)
                    await message.reply(
                        f"🔗 **Прокси назначен**\n"
                        f"Аккаунт: `{acc['email']}`\n"
                        f"Прокси: `{proxy_str[:50]}`",
                        reply_markup=keyboard,
                        parse_mode=ParseMode.MARKDOWN
                    )
                else:
                    await message.reply("❌ Неверный номер", reply_markup=keyboard)
            except (ValueError, IndexError):
                await message.reply("❌ Формат: `3:http://user:pass@1.2.3.4:8080`",
                                    reply_markup=keyboard,
                                    parse_mode=ParseMode.MARKDOWN)
            return

    # ── PROXY CHECK FIRST (before account format, since ip:port looks like email:pass) ──
    from utils.proxy import parse_proxy

    lines = text.strip().split('\n')
    single_line = text.strip()

    # Detect: starts with protocol  OR  ip:port format (no @ sign)
    is_proxy_text = (
        any(single_line.startswith(p) for p in ["http://", "https://", "socks4://", "socks5://"])
        or (":" in single_line and "@" not in single_line
            and single_line.count(":") == 1 and " " not in single_line
            and parse_proxy(single_line) is not None)
        # GoLogin single line check
        or (parse_proxy(single_line) is not None and any(p in single_line.lower() for p in ["socks5", "socks4", "http", "https"]))
        # Multi-line: all lines look like proxies
        or (len(lines) > 1 and all(
            ":" in l and "@" not in l and not l.startswith("/")
            for l in lines if l.strip()
        ))
    )

    if is_proxy_text:
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("🔌 Список прокси", callback_data="admin_proxies")],
            [InlineKeyboardButton("📊 Админ-панель", callback_data="admin_panel")]
        ])
        # Check if it's a file upload or just text
        if len(text) > 500:
            # Save to file
            os.makedirs("proxies", exist_ok=True)
            fpath = f"proxies/import_{user_id}_{int(time.time())}.txt"
            with open(fpath, 'w', encoding='utf-8') as f:
                f.write(text)
            await message.reply(
                f"📄 **Текст сохранён как файл** — `{os.path.basename(fpath)}` (`{len(text)}b`)",
                reply_markup=keyboard,
                parse_mode=ParseMode.MARKDOWN
            )

        added, failed = import_proxies_from_text(text)
        await message.reply(
            f"🔌 **Прокси импортированы**\n✅ Добавлено: `{added}`\n❌ Ошибок: `{failed}`",
            reply_markup=keyboard,
            parse_mode=ParseMode.MARKDOWN
        )
        return

    # Account format: email:pass or email:pass:nick  (must have @ in email part)
    if ":" in text and " " not in single_line[:60]:
        added = 0
        errors = []

        user = get_user(user_id)
        if not user:
            add_user(user_id, message.from_user.first_name or "")
            user = get_user(user_id)
            
        is_adm = await is_admin_user(user_id)
        
        if not is_adm:
            if user.get("status") == "banned":
                await message.reply("⛔ Ваш аккаунт заблокирован.")
                return
            
            # Check trial/sub expiration
            from datetime import datetime
            now_str = get_now().isoformat()
            is_active = False
            trial_until = user.get("trial_until")
            sub_until = user.get("subscription_until")
            
            if trial_until and trial_until >= now_str:
                is_active = True
            elif sub_until and sub_until >= now_str:
                is_active = True
                
            if not is_active:
                await message.reply(
                    "❌ **Добавление невозможно.** Срок действия вашей подписки/триала истек.\n"
                    "Пожалуйста, продлите подписку в меню 💳 Подписка.",
                    reply_markup=InlineKeyboardMarkup([[
                        InlineKeyboardButton("💳 Подписка", callback_data="user_subscription")
                    ]]),
                    parse_mode=ParseMode.MARKDOWN
                )
                return

        for line in lines:
            parts = line.strip().split(':')
            if len(parts) >= 2 and "@" in parts[0]:
                email = parts[0].strip()
                password = parts[1].strip()
                nickname = ':'.join(parts[2:]).strip() if len(parts) > 2 else ""
                
                if not nickname:
                    errors.append(f"{email}: Не указан игровой никнейм персонажа")
                    continue
                
                # Check plan slots limit for non-admins
                if not is_adm:
                    limit = get_user_limit(user_id)
                    current_count = get_user_accounts_count(user_id)
                    if current_count + added >= limit:
                        errors.append(f"{email}: Превышен лимит слотов ({limit} аккаунтов)")
                        continue
                
                # Check email and nickname uniqueness active elsewhere
                if is_value_active_elsewhere("email", email, user_id):
                    errors.append(f"{email}: Почта уже используется другим пользователем")
                    continue
                if is_value_active_elsewhere("nickname", nickname, user_id):
                    errors.append(f"{nickname}: Игровой никнейм уже используется другим пользователем")
                    continue
                
                # Check trial abuse
                if not is_adm and user.get("plan") == "trial":
                    if check_trial_abuse("email", email, user_id):
                        errors.append(f"{email}: Почта ранее использовалась на другом аккаунте (абуз пробного периода)")
                        continue
                    if check_trial_abuse("nickname", nickname, user_id):
                        errors.append(f"{nickname}: Игровой никнейм ранее использовался на другом аккаунте (абуз пробного периода)")
                        continue
                else:
                    # Log first registrar anyway
                    check_trial_abuse("email", email, user_id)
                    check_trial_abuse("nickname", nickname, user_id)
                
                try:
                    add_account(email, password, nickname, owner_tg_id=user_id)
                    added += 1
                except Exception as e:
                    errors.append(f"{email}: {e}")
            elif len(parts) >= 2 and "@" not in parts[0]:
                # Could be ip:port proxy — suggest the user add protocol prefix
                errors.append(f"{line[:40]}: это похоже на прокси `ip:port`, "
                              f"добавь `http://` в начало или используй кнопку Спарсить")
            else:
                errors.append(f"{line[:40]}: неправильный формат")

        msg = f"✅ Добавлено аккаунтов: `{added}`\n"
        if errors:
            msg += f"❌ Ошибок: `{len(errors)}`\n" + "\n".join(f"`{e[:100]}`" for e in errors[:5])

        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("👤 В личный кабинет", callback_data="user_cabinet")],
            [InlineKeyboardButton("🏠 Главное меню", callback_data="back_main")]
        ])
        await message.reply(msg, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)
        return


# ─── DOCUMENT HANDLER ───

async def handle_document(client: Client, message: Message):
    """Handle uploaded files (proxies.txt)"""
    if not message.document:
        return

    user_id = message.from_user.id
    plan = get_setting(f"waiting_receipt_{user_id}", "")
    if plan:
        doc_file_id = message.document.file_id
        text_content = message.caption
        await process_receipt_upload(client, message, user_id, plan, text_content=text_content, document_file_id=doc_file_id)
        return

    # Only admins can upload proxy files
    if not await is_admin_user(user_id):
        await message.reply("⛔ Доступ только администратору")
        return

    # Download file
    file_path = await message.download()
    if not file_path:
        return

    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("🔌 Список прокси", callback_data="admin_proxies")],
        [InlineKeyboardButton("📊 Админ-панель", callback_data="admin_panel")]
    ])

    try:
        with open(file_path, 'r', encoding='utf-8') as f:
            content = f.read()

        added, failed = import_proxies_from_text(content)

        await message.reply(
            f"📄 **Файл загружен**\n"
            f"✅ Добавлено прокси: `{added}`\n"
            f"❌ Ошибок: `{failed}`\n\n"
            f"Проверить статус можно в 🔌 Прокси или Админ-панели.",
            reply_markup=keyboard,
            parse_mode=ParseMode.MARKDOWN
        )
    except Exception as e:
        await message.reply(f"❌ **Ошибка**: `{str(e)[:200]}`",
                            reply_markup=keyboard,
                            parse_mode=ParseMode.MARKDOWN)
    finally:
        # Clean up
        try:
            os.remove(file_path)
        except:
            pass


async def handle_photo(client: Client, message: Message):
    """Handle uploaded screenshots/photos (payment receipts)"""
    user_id = message.from_user.id
    plan = get_setting(f"waiting_receipt_{user_id}", "")
    if plan:
        photo_file_id = message.photo.file_id if hasattr(message.photo, "file_id") else message.photo[-1].file_id
        text_content = message.caption
        await process_receipt_upload(client, message, user_id, plan, text_content=text_content, photo_file_id=photo_file_id)
        return


def sync_check_admin_vote(acc: dict) -> dict:
    from engine.voter import VoteEngine
    from db.models import get_db
    from utils.proxy import resolve_and_verify_proxy
    import re
    from datetime import datetime
    import config

    result = {"success": False, "error": "", "details": ""}

    proxy = ""
    if config.USE_PROXY:
        proxy = resolve_and_verify_proxy(acc.get("proxy", ""), force_check=True)
        if not proxy and acc.get("proxy"):
            proxy = resolve_and_verify_proxy("", force_check=True)
        if not proxy:
            result["error"] = "нет доступных рабочих прокси"
            return result

    engine = VoteEngine()
    try:
        engine._create_driver(proxy=proxy)
        if engine.login(acc["email"], acc["password"]):
            engine.driver.get(f"{config.MMOTOP_URL}/users/votes")
            engine._random_delay(3, 5)

            html = engine.driver.page_source
            tbody_match = re.search(r'<tbody>(.*?)</tbody>', html, re.DOTALL | re.IGNORECASE)

            if tbody_match:
                tbody_html = tbody_match.group(1)
                rows = re.findall(r'<tr[^>]*>(.*?)</tr>', tbody_html, re.DOTALL | re.IGNORECASE)

                data_rows = []
                for row in rows:
                    cells = re.findall(r'<td[^>]*>(.*?)</td>', row, re.DOTALL | re.IGNORECASE)
                    if len(cells) >= 4:
                        data_rows.append(cells)

                if data_rows:
                    history_lines = []
                    conn = get_db()
                    for idx, cells in enumerate(data_rows[:5]):
                        date_str = re.sub(r'<[^>]+>', '', cells[0]).strip()
                        ip_str = re.sub(r'<[^>]+>', '', cells[1]).strip()
                        nick_str = re.sub(r'<[^>]+>', '', cells[2]).strip()
                        votes_count = re.sub(r'<[^>]+>', '', cells[3]).strip()
                        status_str = re.sub(r'<[^>]+>', '', cells[4]).strip() if len(cells) > 4 else "активен"

                        history_lines.append(
                            f"`{idx+1}.` **{date_str}** | IP: `{ip_str}`\n"
                            f"   Ник: `{nick_str}` | Голосов: `{votes_count}` | Статус: `{status_str}`"
                        )

                        parts = date_str.split(" ")[0].split("-")
                        if len(parts) == 3:
                            db_date_str = f"{parts[2]}-{parts[1]}-{parts[0]}"
                            conn.execute(
                                "UPDATE votes SET confirmed=1, confirmed_at=? "
                                "WHERE account_id=? AND confirmed=0 AND voted_at LIKE ?",
                                (datetime.now().isoformat(), acc["id"], f"{db_date_str}%")
                            )

                    conn.commit()
                    result["success"] = True
                    result["details"] = "\n\n".join(history_lines)
                else:
                    result["error"] = "История голосов пуста"
            else:
                result["error"] = "Не найдена таблица с голосами"
        else:
            result["error"] = engine.last_login_error or "Не удалось войти"
        engine.close()
    except Exception as e:
        result["error"] = f"Ошибка — `{str(e)[:120]}`"
        try:
            engine.close()
        except:
            pass

    return result


async def show_admin_check_vote_list(client: Client, callback: CallbackQuery):
    """Show list of accounts for checking votes"""
    accounts = get_all_accounts()
    if not accounts:
        await callback.answer("Нет аккаунтов для проверки", show_alert=True)
        return

    text = (
        "🔍 **Проверка голосов (Админ)**\n\n"
        "Выберите аккаунт, для которого вы хотите проверить голос в истории MMOTOP:"
    )

    keyboard = InlineKeyboardMarkup([])
    keyboard.inline_keyboard.append([
        InlineKeyboardButton("🔍 Проверить все", callback_data="admin_chk_vote_all")
    ])
    for acc in accounts:
        btn_text = f"👤 {acc['nickname'] or acc['email']}"
        keyboard.inline_keyboard.append([
            InlineKeyboardButton(btn_text, callback_data=f"admin_chk_vote_{acc['id']}")
        ])

    keyboard.inline_keyboard.append([
        InlineKeyboardButton("◀ Назад к аккаунтам", callback_data="admin_accounts")
    ])

    await callback.message.edit_text(text, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)
    await callback.answer()


async def show_admin_screenshot_lk_list(client: Client, callback: CallbackQuery):
    """Show list of accounts for taking screenshots"""
    accounts = get_all_accounts()
    if not accounts:
        await callback.answer("Нет аккаунтов для скриншотов", show_alert=True)
        return

    text = (
        "📸 **Скриншот ЛК (Админ)**\n\n"
        "Выберите аккаунт, для которого вы хотите снять скриншот истории в ЛК MMOTOP:"
    )

    keyboard = InlineKeyboardMarkup([])
    keyboard.inline_keyboard.append([
        InlineKeyboardButton("📸 Снять скриншоты для всех", callback_data="admin_scr_lk_all")
    ])
    for acc in accounts:
        btn_text = f"👤 {acc['nickname'] or acc['email']}"
        keyboard.inline_keyboard.append([
            InlineKeyboardButton(btn_text, callback_data=f"admin_scr_lk_{acc['id']}")
        ])

    keyboard.inline_keyboard.append([
        InlineKeyboardButton("◀ Назад к аккаунтам", callback_data="admin_accounts")
    ])

    await callback.message.edit_text(text, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)
    await callback.answer()


async def handle_admin_check_vote(client: Client, callback: CallbackQuery):
    """Start check vote process for a specific account"""
    acc_id_str = callback.data.replace("admin_chk_vote_", "")
    try:
        acc_id = int(acc_id_str)
    except ValueError:
        await callback.answer("Неверный ID аккаунта", show_alert=True)
        return

    acc = get_account(acc_id)
    if not acc:
        await callback.answer("Аккаунт не найден", show_alert=True)
        return

    await callback.message.edit_text(
        f"🔍 **Проверка голосов для {acc['nickname'] or acc['email']}...**\n\n"
        "Бот заходит на сайт под этим аккаунтом и считывает историю.\n"
        "Пожалуйста, подождите...",
        parse_mode=ParseMode.MARKDOWN
    )
    await callback.answer()

    res = await asyncio.to_thread(sync_check_admin_vote, acc)

    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("◀ Назад к списку", callback_data="admin_check_vote_list")
    ]])

    if res["success"]:
        text = (
            f"✅ **Результат проверки {acc['email']}:**\n\n"
            f"{res['details']}\n\n"
            f"База данных обновлена."
        )
    else:
        text = (
            f"❌ **Результат проверки {acc['email']}:**\n\n"
            f"Ошибка: {res['error']}"
        )

    await callback.message.edit_text(text, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)


async def handle_admin_screenshot_lk(client: Client, callback: CallbackQuery):
    """Start screenshot creation for a specific account"""
    acc_id_str = callback.data.replace("admin_scr_lk_", "")
    try:
        acc_id = int(acc_id_str)
    except ValueError:
        await callback.answer("Неверный ID аккаунта", show_alert=True)
        return

    acc = get_account(acc_id)
    if not acc:
        await callback.answer("Аккаунт не найден", show_alert=True)
        return

    await callback.message.edit_text(
        f"📸 **Создание скриншота для {acc['nickname'] or acc['email']}...**\n\n"
        "Бот выполняет вход и сохраняет скриншот.\n"
        "Пожалуйста, подождите (~20-30 секунд)...",
        parse_mode=ParseMode.MARKDOWN
    )
    await callback.answer()

    res = await asyncio.to_thread(sync_run_screenshot_for_account, acc, acc_id)

    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("◀ Назад к списку", callback_data="admin_screenshot_lk_list")
    ]])

    if res["success"]:
        try:
            await client.send_photo(
                chat_id=callback.message.chat.id,
                photo=res["filepath"],
                caption=f"📸 **Скриншот ЛК для {acc['nickname'] or acc['email']}**",
                reply_markup=keyboard,
                parse_mode=ParseMode.MARKDOWN
            )
            await callback.message.delete()
        except Exception as pe:
            await callback.message.edit_text(
                f"✅ **Скриншот создан**, но не удалось отправить фото: `{pe}`\n"
                f"Путь на сервере: `{res['filepath']}`",
                reply_markup=keyboard,
                parse_mode=ParseMode.MARKDOWN
            )
    else:
        if res.get("filepath") and os.path.exists(res["filepath"]):
            try:
                await client.send_photo(
                    chat_id=callback.message.chat.id,
                    photo=res["filepath"],
                    caption=f"❌ **Ошибка ЛК для {acc['nickname'] or acc['email']}**\n"
                            f"Ошибка: `{res['error']}`",
                    reply_markup=keyboard,
                    parse_mode=ParseMode.MARKDOWN
                )
                await callback.message.delete()
            except Exception as pe:
                await callback.message.edit_text(
                    f"❌ **Ошибка:** `{res['error']}`\n"
                    f"Скриншот ошибки сохранен на сервере: `{res['filepath']}`",
                    reply_markup=keyboard,
                    parse_mode=ParseMode.MARKDOWN
                )
        else:
            await callback.message.edit_text(
                f"❌ **Не удалось сделать скриншот**\n\n"
                f"Ошибка: `{res['error']}`",
                reply_markup=keyboard,
                parse_mode=ParseMode.MARKDOWN
            )


async def handle_admin_check_vote_all(client: Client, callback: CallbackQuery):
    """Check vote history for all accounts in sequence"""
    accounts = get_all_accounts()
    if not accounts:
        await callback.answer("Нет аккаунтов для проверки", show_alert=True)
        return

    await callback.answer()

    status_lines = []
    for acc in accounts:
        status_lines.append(f"👤 {acc['nickname'] or acc['email']}: ⏳ Ожидание...")

    status_text = "🔍 **Массовая проверка голосов...**\n\n" + "\n".join(status_lines)
    msg = await callback.message.edit_text(status_text, parse_mode=ParseMode.MARKDOWN)

    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("◀ Назад к списку", callback_data="admin_check_vote_list")
    ]])

    for idx, acc in enumerate(accounts):
        status_lines[idx] = f"👤 {acc['nickname'] or acc['email']}: 🔄 Проверяем..."
        status_text = "🔍 **Массовая проверка голосов...**\n\n" + "\n".join(status_lines)
        try:
            await msg.edit_text(status_text, parse_mode=ParseMode.MARKDOWN)
        except Exception:
            pass

        res = await asyncio.to_thread(sync_check_admin_vote, acc)

        if res["success"]:
            status_lines[idx] = f"👤 {acc['nickname'] or acc['email']}: ✅ Голос найден"
        else:
            status_lines[idx] = f"👤 {acc['nickname'] or acc['email']}: ❌ Ошибка ({res['error']})"

        status_text = "🔍 **Массовая проверка голосов...**\n\n" + "\n".join(status_lines)
        try:
            await msg.edit_text(status_text, parse_mode=ParseMode.MARKDOWN)
        except Exception:
            pass

    status_text = "🔍 **Массовая проверка голосов завершена!**\n\n" + "\n".join(status_lines)
    try:
        await msg.edit_text(status_text, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)
    except Exception:
        pass


async def handle_admin_screenshot_all(client: Client, callback: CallbackQuery):
    """Take screenshots of LK for all accounts in sequence"""
    accounts = get_all_accounts()
    if not accounts:
        await callback.answer("Нет аккаунтов для скриншотов", show_alert=True)
        return

    await callback.answer()

    status_lines = []
    for acc in accounts:
        status_lines.append(f"👤 {acc['nickname'] or acc['email']}: ⏳ Ожидание...")

    status_text = "📸 **Массовое снятие скриншотов ЛК...**\n\n" + "\n".join(status_lines)
    msg = await callback.message.edit_text(status_text, parse_mode=ParseMode.MARKDOWN)

    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("◀ Назад к списку", callback_data="admin_screenshot_lk_list")
    ]])

    for idx, acc in enumerate(accounts):
        status_lines[idx] = f"👤 {acc['nickname'] or acc['email']}: 🔄 Снимаем скриншот..."
        status_text = "📸 **Массовое снятие скриншотов ЛК...**\n\n" + "\n".join(status_lines)
        try:
            await msg.edit_text(status_text, parse_mode=ParseMode.MARKDOWN)
        except Exception:
            pass

        res = await asyncio.to_thread(sync_run_screenshot_for_account, acc, acc["id"])

        if res["success"]:
            status_lines[idx] = f"👤 {acc['nickname'] or acc['email']}: ✅ Скриншот готов"
            try:
                await client.send_photo(
                    chat_id=callback.message.chat.id,
                    photo=res["filepath"],
                    caption=f"📸 **Скриншот ЛК для {acc['nickname'] or acc['email']}**",
                    parse_mode=ParseMode.MARKDOWN
                )
            except Exception as pe:
                status_lines[idx] = f"👤 {acc['nickname'] or acc['email']}: ✅ Скриншот готов (ошибка отправки: {pe})"
        else:
            status_lines[idx] = f"👤 {acc['nickname'] or acc['email']}: ❌ Ошибка ({res['error']})"
            if res.get("filepath") and os.path.exists(res["filepath"]):
                try:
                    await client.send_photo(
                        chat_id=callback.message.chat.id,
                        photo=res["filepath"],
                        caption=f"❌ **Ошибка ЛК для {acc['nickname'] or acc['email']}**\nОшибка: `{res['error']}`",
                        parse_mode=ParseMode.MARKDOWN
                    )
                except:
                    pass

        status_text = "📸 **Массовое снятие скриншотов ЛК...**\n\n" + "\n".join(status_lines)
        try:
            await msg.edit_text(status_text, parse_mode=ParseMode.MARKDOWN)
        except Exception:
            pass

    status_text = "📸 **Массовое снятие скриншотов завершена!**\n\n" + "\n".join(status_lines)
    try:
        await msg.edit_text(status_text, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)
    except Exception:
        pass


# ─── SETUP ───

def setup_handlers(app: Client):
    app.on_message(filters.command("start"))(cmd_start)
    app.on_message(filters.command("admin"))(cmd_admin)
    app.on_message(filters.command("me"))(cmd_me)
    app.on_message(filters.command("link_account"))(cmd_link_account)
    app.on_message(filters.command("my_votes"))(cmd_my_votes)
    app.on_message(filters.command("proof"))(cmd_proof)
    app.on_callback_query()(handle_callback)
    app.on_message(filters.text & ~filters.command(""))(handle_text_message)
    app.on_message(filters.document)(handle_document)
    app.on_message(filters.photo)(handle_photo)
