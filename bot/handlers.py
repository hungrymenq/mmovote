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
    get_account, get_user_accounts,
    get_unconfirmed_votes, confirm_vote,
    check_trial_abuse, is_value_active_elsewhere, get_user_limit,
    get_user_accounts_count, update_user_subscription, ban_user,
    get_now, save_vote_result, add_audit_log,
)
from engine.voter import VoteEngine
from utils.proxy import (
    parse_proxy, get_proxy_formats_help, check_proxy, update_proxy_status,
    assign_proxy_to_account, import_proxies_from_text, redact_proxy,
)
logger = logging.getLogger("mmovote.bot")
import re
EMAIL_RE = re.compile(r'^[^@\s]+@[^@\s]+\.[^@\s]{2,}$')

def validate_account_input(email: str, password: str, nickname: str) -> Optional[str]:
    """Валидация полей аккаунта. Возвращает текст ошибки или None."""
    if not EMAIL_RE.match(email):
        return "Неверный формат email."
    if len(password) < 4:
        return "Пароль слишком короткий (минимум 4 символа)."
    if len(password) > 100:
        return "Пароль слишком длинный."
    if len(nickname) > 50:
        return "Никнейм слишком длинный (максимум 50 символов)."
    return None

def sanitize_input(text: str) -> str:
    """Очистка строк от спецсимволов разметки Markdown/HTML для безопасности"""
    return text.replace("<", "").replace(">", "").replace("`", "").replace("*", "")


def parse_account_line(line: str) -> dict:
    parts = line.strip().split(":", 1)
    if len(parts) < 2 or "@" not in parts[0]:
        return {"error": "Формат: почта:пароль:игровой ник"}
    email = sanitize_input(parts[0].strip())
    # Последний разделитель отделяет ник; двоеточия внутри пароля сохраняются.
    fields = parts[1].rsplit(":", 1)
    password = fields[0].strip()
    nickname = sanitize_input(fields[1].strip()) if len(fields) > 1 else ""
    validation_error = validate_account_input(email, password, nickname)
    if validation_error:
        return {"error": validation_error, "email": email, "password": password, "nickname": nickname}
    return {"error": None, "email": email, "password": password, "nickname": nickname}

# Patch CallbackQuery.answer to globally prevent crashes if queries expire or are already answered

# and patch Message.edit_text / Client.edit_message_text to ignore MessageNotModified errors
try:
    from pyrogram.errors import QueryIdInvalid, MessageNotModified, MediaCaptionTooLong
    from pyrogram.types import Message
    from pyrogram import Client
    _original_callback_answer = CallbackQuery.answer

    async def _safe_callback_answer(self, *args, **kwargs):
        try:
            return await _original_callback_answer(self, *args, **kwargs)
        except QueryIdInvalid:
            pass  # Query already answered or expired
        except Exception as e:
            logger.warning(f'Не удалось ответить на нажатие кнопки: {e}')
    CallbackQuery.answer = _safe_callback_answer
    _original_edit_text = Message.edit_text

    async def _safe_edit_text(self, *args, **kwargs):
        try:
            return await _original_edit_text(self, *args, **kwargs)
        except MessageNotModified:
            return self
        except MediaCaptionTooLong:
            try:
                chat_id = self.chat.id
                text = kwargs.get("text", args[0] if args else "")
                reply_markup = kwargs.get("reply_markup", None)
                parse_mode = kwargs.get("parse_mode", None)
                await self.delete()
                return await self._client.send_message(
                    chat_id=chat_id,
                    text=text,
                    reply_markup=reply_markup,
                    parse_mode=parse_mode
                )
            except Exception as send_err:
                logger.error(f'Не удалось fallback send_message after MediaCaptionTooLong: {send_err}')
                raise
    Message.edit_text = _safe_edit_text
    _original_client_edit_text = Client.edit_message_text

    async def _safe_client_edit_text(self, *args, **kwargs):
        try:
            return await _original_client_edit_text(self, *args, **kwargs)
        except MessageNotModified:
            return True
        except MediaCaptionTooLong:
            try:
                chat_id = kwargs.get("chat_id", args[0] if len(args) > 0 else None)
                message_id = kwargs.get("message_id", args[1] if len(args) > 1 else None)
                text = kwargs.get("text", args[2] if len(args) > 2 else "")
                reply_markup = kwargs.get("reply_markup", None)
                parse_mode = kwargs.get("parse_mode", None)
                if chat_id and message_id:
                    await self.delete_messages(chat_id, message_id)
                    return await self.send_message(
                        chat_id=chat_id,
                        text=text,
                        reply_markup=reply_markup,
                        parse_mode=parse_mode
                    )
            except Exception as send_err:
                logger.error(f'Не удалось fallback client.send_message after MediaCaptionTooLong: {send_err}')
                raise
    Client.edit_message_text = _safe_client_edit_text
except Exception as patch_err:
    logger.error(f'Не удалось настроить защитные обёртки Telegram: {patch_err}')
voting_in_progress = False
voting_cancel_requested = False
promo_activation_in_progress = False
promo_cancel_requested = False
voting_results = []
voting_lock = asyncio.Lock()
_promo_lock = asyncio.Lock()
_voting_task = None
voting_file_lock_fd = None


def _vote_lock_path() -> str:
    import tempfile
    return os.path.join(tempfile.gettempdir(), "mmovote_voting.lock")


def _try_acquire_file_vote_lock() -> Optional[int]:
    lock_path = _vote_lock_path()
    try:
        fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(os.getpid()).encode())
        return fd
    except FileExistsError:
        from utils.process_lock import vote_lock_owner_is_alive
        is_stale = not vote_lock_owner_is_alive(lock_path)
        if not is_stale:
            return None
        try:
            os.unlink(lock_path)
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode())
            return fd
        except Exception as ex:
            logger.warning(f'Не удалось восстановить блокировку голосования: {ex}')
            return None


def _release_file_vote_lock(fd: Optional[int]) -> None:
    if fd is None:
        return
    lock_path = _vote_lock_path()
    try:
        os.close(fd)
    except OSError:
        pass
    try:
        if os.path.exists(lock_path):
            os.unlink(lock_path)
    except OSError as ex:
        logger.warning(f'Не удалось освободить блокировку голосования {lock_path}: {ex}')
import threading

# ─── PROMO CACHE ───

class PromoCache:
    """In-memory cache for promo activation history with periodic DB flush and automatic daily invalidation"""

    def __init__(self):
        self.cache = {}  # {nick: set(tab_indices)}
        self.dirty = False
        self.last_save = time.time()
        self._loaded = False
        self.loaded_date = ""
        self.lock = threading.RLock()

    def _check_date(self):
        """Check if date changed, and invalidate cache if it did"""
        from db.models import get_now
        today = get_now().strftime("%Y-%m-%d")
        if self.loaded_date != today:
            if self.loaded_date:
                logger.info(f'Кеш промокодов: дата изменилась ({self.loaded_date} -> {today}); кеш обновляется.')
            self.cache.clear()
            self.dirty = False
            self._loaded = False
            self.loaded_date = today

    def load(self, force: bool = False):
        """Загрузить успешные и уже нажатые неопределённые отправки активных кодов."""
        with self.lock:
            self._check_date()
            if self._loaded and not force:
                return
            from db.models import get_setting, get_db, get_now
            from utils.discord_parser import LINK_PATTERN, promo_form_identity
            today = get_now().strftime("%Y-%m-%d")
            
            # Load active promo codes from settings
            promos = [get_setting(f"promo_code_{i+1}", "").strip() for i in range(5)]
            active_promos = [p for p in promos if p]
            
            if not active_promos:
                self.cache = {}
                self._loaded = True
                self.loaded_date = today
                logger.info('Кеш промокодов: действующих кодов нет')
                return
                
            conn = get_db()
            slots_by_pair = {}
            for tab, code in enumerate(promos):
                link = get_setting(f"promo_link_{tab + 1}").strip()
                if code and LINK_PATTERN.fullmatch(link):
                    slots_by_pair[(code, promo_form_identity(link))] = tab
            placeholders = ",".join(["?"] * len(active_promos))
            query = f"""
                SELECT nick, tab_index, promo, link FROM promo_history
                WHERE status IN ('success', 'uncertain')
                AND promo IN ({placeholders})
            """
            try:
                rows = conn.execute(query, active_promos).fetchall()
                self.cache = {}
                for r in rows:
                    nick = r["nick"]
                    tab = r["tab_index"]
                    promo_val = r["promo"]
                    if 0 <= tab < len(promos) and promos[tab] == promo_val:
                        self.cache.setdefault(nick, set()).add(tab)
                    link = r["link"] or ""
                    if LINK_PATTERN.fullmatch(link):
                        # Старые отправки могли записаться под чужим номером после перестановки.
                        corrected_tab = slots_by_pair.get((promo_val, promo_form_identity(link)))
                        if corrected_tab is not None:
                            self.cache.setdefault(nick, set()).add(corrected_tab)
                logger.info(f'Кеш промокодов загружен за {today}: {sum((len(v) for v in self.cache.values()))} отправок действующих кодов')
            except Exception as e:
                logger.warning(f'Ошибка загрузки кеша промокодов; используем дневную историю: {e}')
                from db.models import get_all_success_promo_history_today
                self.cache = get_all_success_promo_history_today()
                
            self._loaded = True
            self.loaded_date = today

    def is_sent(self, nick: str, tab_index: int) -> bool:
        """Check if promo was already sent for this nick+form"""
        with self.lock:
            self._check_date()
            if not self._loaded:
                self.load()
            return tab_index in self.cache.get(nick, set())

    def mark_sent(self, nick: str, tab_index: int):
        """Mark promo as sent in memory"""
        with self.lock:
            self._check_date()
            if not self._loaded:
                self.load()
            if nick not in self.cache:
                self.cache[nick] = set()
            self.cache[nick].add(tab_index)
            self.dirty = True
            self._maybe_flush()

    def clear(self):
        """Clear cache and reset loaded state"""
        with self.lock:
            self.cache.clear()
            self.dirty = False
            self._loaded = False
            self.loaded_date = ""

    def _maybe_flush(self):
        """Flush to DB if 30 seconds passed since last save"""
        if self.dirty and (time.time() - self.last_save > 30):
            self.flush()

    def flush(self):
        """Mark cache clean (записи promo_history сохраняются немедленно при каждой отправке)."""
        with self.lock:
            if not self.dirty:
                return
            self.last_save = time.time()
            self.dirty = False

# Global promo cache instance
promo_cache = PromoCache()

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
        in_memory=True,
    )
    return app

async def is_admin_user(tg_id: int) -> bool:
    if tg_id in config.ADMIN_IDS:
        return True
    user = get_user(tg_id)
    return bool(user and user.get("is_admin") == 1 and (user.get("status") or "active") == "active")

# ─── HELPERS ───

def make_account_text(acc: dict) -> str:
    """Format a single account for display"""
    status_emoji = {"active": "✅", "error": "❌", "banned": "🚫"}.get(acc["status"], "❓")
    last_vote = acc["last_vote"][:16] if acc["last_vote"] else "никогда"
    status_text = {'active': 'Активен', 'error': 'Ошибка входа', 'banned': 'Заблокирован',
                   'unactivated': 'Почта не подтверждена'}.get(acc['status'], 'Приостановлен')
    return (
        f"{status_emoji} `{acc['email']}`\n"
        f"   Ник: `{acc['nickname'] or 'не указан'}`\n"
        f"   Голосов: `{acc['votes_total']}` | Последний: `{last_vote}`\n"
        f"   Статус: `{status_text}`\n"
    )

async def notify_admin(client: Client, text: str):
    """Send notification to all admins"""
    for admin_id in config.ADMIN_IDS:
        try:
            await client.send_message(admin_id, text, parse_mode=ParseMode.MARKDOWN)
        except Exception as e:
            logger.error(f'Не удалось уведомить администратора {admin_id}: {e}')

def build_start_text(is_admin: bool, trial_days: int = 7, account_limit: int = 3) -> str:
    common_text = (
        "🤖 **MMOVote Bot**\n\n"
        "Бот помогает ежедневно голосовать на **all.mmotop.ru** и отслеживать результат по каждому аккаунту.\n\n"
        "**Что доступно в личном кабинете:**\n"
        "• добавление и редактирование аккаунтов MMOTOP;\n"
        "• личные прокси и общая проверка прокси;\n"
        "• ручной запуск и ежедневное автоголосование;\n"
        "• история, статусы, скриншоты и проверка подтверждения;\n"
        "• подписка и связь с администрацией.\n\n"
    )
    if is_admin:
        return (
            f"{common_text}"
            "🛡 **Роль:** `Администратор`\n\n"
            "Вы можете управлять пользователями, аккаунтами, прокси, расписанием и проверкой голосов через кнопки панели управления ниже."
        )
    return (
        f"{common_text}"
        f"🎁 Пробный период: **{trial_days} дней**. Лимит аккаунтов: **{account_limit}**.\n\n"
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
    "waiting_add_account",
    "waiting_admin_search_user",
    "waiting_admin_add_account",
    "waiting_admin_setlimit_user",
    "edit_vote_time_pending",
    "delete_account_pending",
    "edit_account_pending",
    "assign_proxy_pending",
    "waiting_promo_add_nick",
    "waiting_user_add_promo",
    "waiting_admin_add_promo",
    "waiting_admin_upload_screenshot",
    "waiting_admin_set_promo_link",
    "waiting_admin_set_promo_time",
    "waiting_payment_amount",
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
    from db.models import get_db
    keys = [_pending_key(key, user_id) for key in _ADMIN_PENDING_KEYS] + [
        f"edit_user_{user_id}",
        f"delete_user_{user_id}",
        f"alert_{user_id}",
        f"waiting_receipt_{user_id}",
    ]
    conn = get_db()
    with conn:
        conn.executemany(
            "INSERT OR REPLACE INTO settings (key, value) VALUES (?, '')",
            [(key,) for key in keys],
        )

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

async def cmd_start(client: Client, message: Message, edit: bool = False, user_id: int = None):
    if not user_id:
        if message.from_user and message.from_user.is_bot:
            user_id = message.chat.id
        else:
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
    from db.runtime import record_event
    record_event(user_id, "started")
    is_adm = await is_admin_user(user_id)
    if is_adm:
        keyboard = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("👤 Личный кабинет", callback_data="user_cabinet"),
                InlineKeyboardButton("🎁 Промокоды Rebirth", callback_data="user_promocodes")
            ],
            [
                InlineKeyboardButton("🛡 Админка MMOVote", callback_data="admin_panel"),
                InlineKeyboardButton("⚙️ Админка Промокодов", callback_data="admin_promocodes")
            ]
        ])
        text = build_start_text(is_admin=True)
    else:
        keyboard = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("👤 Личный кабинет", callback_data="user_cabinet"),
                InlineKeyboardButton("🎁 Промокоды Rebirth", callback_data="user_promocodes")
            ]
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
            logger.warning(f'Не удалось обновить главное меню: {e}')
    await message.reply(
        text,
        reply_markup=keyboard,
        parse_mode=ParseMode.MARKDOWN,
        disable_web_page_preview=True
    )

def admin_vote_summary(admin_id: int) -> str:
    from collections import Counter
    from bot.vote_reports import report_rows, WAITING_STATUSES, ERROR_STATUSES
    stats = get_today_stats()
    counts = Counter(row['status'] for row in report_rows(admin_id, get_now().date().isoformat()))
    waiting = sum(counts[status] for status in WAITING_STATUSES)
    errors = sum(counts[status] for status in ERROR_STATUSES)
    lines = [
        f"👥 Аккаунтов: `{stats['total']}` · активных: `{stats['active']}`",
        f"📨 Отправлено без ошибки: `{stats['votes_today']}`",
        f"✅ Подтверждено: `{counts['confirmed']}` · ⏳ На сверке: `{waiting}`",
        f"🌐 Ждут прокси: `{counts['deferred']}` · ❌ С ошибкой: `{errors}`",
    ]
    if counts['already_voted']:
        lines.append(f"ℹ️ Уже голосовали: `{counts['already_voted']}`")
    lines.extend([
        '', '📈 **Попытки за день**',
        f"Записей: `{stats['attempts_today']}` · сбоев: `{stats['errors']}` · ожиданий прокси: `{stats['deferred']}`",
    ])
    return '\n'.join(lines)


async def cmd_admin(client: Client, message: Message):
    if not await is_admin_user(message.from_user.id):
        await message.reply("⛔ Нет доступа.")
        return
    global voting_in_progress
    text = (
        f"⚡ **Панель Администратора MMOVote**\n\n"
        f"{admin_vote_summary(message.from_user.id)}\n\n"
        f"⚙️ **Режим работы:**\n"
        f"└ 🚦 Статус: {'🔴 Идёт голосование...' if voting_in_progress else '🟢 В режиме ожидания'}"
    )
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("▶ Запустить" if not voting_in_progress else "⏹ Остановить",
                              callback_data="start_voting" if not voting_in_progress else "stop_voting")],
        [InlineKeyboardButton("🔄 Сбросить", callback_data="reset_voting")],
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
    accounts = get_user_accounts(user_id)
    if not accounts:
        await message.reply(
            "⚠️ **У вас нет зарегистрированных аккаунтов.**\n"
            "Сначала добавьте аккаунт в личном кабинете.",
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
    text = "📊 **История ваших голосов (последние 10):**\n\n"
    if not rows:
        text += "История голосов пуста. Бот еще не запускал голосование для ваших аккаунтов."
    else:
        for r in rows:
            voted_time = r["voted_at"][:16].replace("T", " ")
            if r["confirmed"]:
                status = "✅ Засчитан"
            elif r["already_voted"]:
                status = "✅ Засчитан (уже голосовал)"
            elif r["error"]:
                status = f"❌ Ошибка ({r['error'][:30]})"
            else:
                status = "⏳ Ожидает проверки"
            text += (
                f"👤 `{r['nickname'] or r['email']}`\n"
                f"   📅 `{voted_time}` — {status}\n\n"
            )
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("👤 В личный кабинет", callback_data="user_cabinet")
    ]])
    await message.reply(text[:4000], reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)

async def user_votes_history_cb(client: Client, callback: CallbackQuery):
    """Show last 10 votes for user (callback version of /my_votes)."""
    user_id = callback.from_user.id
    add_user(user_id, callback.from_user.first_name or "")
    accounts = get_user_accounts(user_id)
    if not accounts:
        await callback.answer("⚠️ У вас нет зарегистрированных аккаунтов", show_alert=True)
        return
    from db.models import get_db
    conn = get_db()
    acc_ids = [a["id"] for a in accounts]
    placeholders = ",".join("?" for _ in acc_ids)
    rows = conn.execute(
        f"SELECT v.*, a.email, a.nickname FROM votes v JOIN accounts a ON v.account_id = a.id WHERE v.account_id IN ({placeholders}) ORDER BY v.voted_at DESC LIMIT 10",
        acc_ids
    ).fetchall()
    text = "📊 История ваших голосов (последние 10):\n\n"
    if not rows:
        text += "История голосов пуста."
    else:
        for r in rows:
            voted_time = r["voted_at"][:16].replace("T", " ")
            if r["confirmed"]:
                status = "✅ Засчитан"
            elif r["already_voted"]:
                status = "✅ Засчитан (уже голосовал)"
            elif r["error"]:
                status = f"❌ Ошибка ({r['error'][:30]})"
            else:
                status = "⏳ Ожидает проверки"
            text += f"👤 {r['nickname'] or r['email']}\n   📅 {voted_time} — {status}\n\n"
    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("👤 В личный кабинет", callback_data="user_cabinet")]])
    try:
        await callback.message.edit_text(text[:4000], reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)
    except Exception:
        await callback.message.reply(text[:4000], reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)
    await callback.answer()

async def cmd_proof(client: Client, message: Message):
    """Command to get the last vote screenshot for user's accounts"""
    user_id = message.from_user.id
    add_user(user_id, message.from_user.first_name or "")
    accounts = get_user_accounts(user_id)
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
        update_user_subscription(user_id, "paid", 30, limit=slots, admin_id=callback.from_user.id)
        plan_display = f"Оплаченный ({slots} слотов)"
    else:
        plan = parts[2]
        user_id = int(parts[3])
        update_user_subscription(user_id, plan, 30, admin_id=callback.from_user.id)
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
        logger.warning(f'Не удалось уведомить пользователя {user_id} об активации подписки: {e}')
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
        logger.warning(f'Не удалось уведомить пользователя {user_id} об отказе: {e}')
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
    accounts = get_user_accounts(target_tg_id)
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
            keyboard_rows.append([
                InlineKeyboardButton(f"⚡ Голосовать #{acc_id}", callback_data=f"adm_usr_voteacc_{acc_id}_{target_tg_id}"),
                InlineKeyboardButton(f"🔍 Проверить #{acc_id}", callback_data=f"adm_usr_chkacc_{acc_id}_{target_tg_id}"),
                InlineKeyboardButton(f"📸 Скриншот #{acc_id}", callback_data=f"adm_usr_scracc_{acc_id}_{target_tg_id}"),
            ])
    keyboard_rows.append([InlineKeyboardButton("💰 Записать сумму оплаты", callback_data=f"operations_payment_{target_tg_id}")])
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
        update_user_subscription(target_tg_id, plan, days, limit=limit, admin_id=callback.from_user.id)
    await show_admin_user_detail(client, callback, target_tg_id)

async def handle_admin_user_extend_callback(client: Client, callback: CallbackQuery):
    parts = callback.data.split("_")
    days = int(parts[3])
    target_tg_id = int(parts[4])
    user = get_user(target_tg_id)
    if user:
        from datetime import datetime, timedelta
        from db.models import get_db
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
        conn.execute('INSERT INTO subscription_payments(user_id,admin_id,plan,days,created_at) VALUES (?,?,?,?,?)',
                     (target_tg_id,callback.from_user.id,user.get('plan','paid'),days,get_now().isoformat()))
        conn.commit()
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
    acc = get_account(acc_id)
    if not acc or acc.get("owner_tg_id") != target_tg_id:
        await callback.answer("Аккаунт не найден или принадлежит другому юзеру", show_alert=True)
        return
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
    conn.execute("UPDATE accounts SET votes_today=0, last_vote=NULL, next_vote_allowed=NULL WHERE id=?", (acc_id,))
    conn.commit()
    add_audit_log(target_tg_id, "admin_reset_account", f"acc_id={acc_id}", admin_id=callback.from_user.id)
    await callback.answer(f"🔄 votes_today сброшен для аккаунта #{acc_id}", show_alert=True)
    await show_admin_user_detail(client, callback, target_tg_id)

async def handle_admin_user_ban_account_callback(client: Client, callback: CallbackQuery):
    """Toggle per-account status between active/banned."""
    parts = callback.data.split("_")
    acc_id = int(parts[3])
    target_tg_id = int(parts[4])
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
        "SELECT id, voted_at, confirmed, error, already_voted FROM votes WHERE account_id=? ORDER BY id DESC LIMIT 10",
        (acc_id,),
    ).fetchall()
    if not rows:
        text = f"📋 **История голосов для аккаунта #{acc_id}**\n\n_Нет голосов._"
    else:
        text = f"📋 **История голосов для аккаунта #{acc_id}** (последние 10)\n\n"
        for r in rows:
            v_id, voted_at, confirmed, error = r["id"], r["voted_at"], r["confirmed"], r["error"]
            status = "✅" if confirmed or r["already_voted"] else ("❌" if error else "⏳")
            label_already = " (уже голосовал)" if r["already_voted"] and not confirmed else ""
            err = f" ❌ {error[:50]}" if error else ""
            text += f"{status} `#{v_id}` {voted_at}{label_already}{err}\n"
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("◀ Назад к юзеру", callback_data=f"adm_usr_det_{target_tg_id}")
    ]])
    await callback.message.edit_text(text, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)
    await callback.answer()

async def handle_admin_user_vote_account_callback(client: Client, callback: CallbackQuery):
    """Точечный запуск обновляет общий список без отдельного фото результата."""
    global voting_in_progress
    acc_id = int(callback.data.split('_')[3])
    acc = get_account(acc_id)
    if not acc:
        await callback.answer("Аккаунт не найден", show_alert=True)
        return
    if voting_in_progress or voting_lock.locked():
        await callback.answer("Голосование уже выполняется", show_alert=True)
        return
    file_lock = _try_acquire_file_vote_lock()
    if file_lock is None:
        await callback.answer("Другой процесс уже голосует", show_alert=True)
        return
    await callback.answer("Результат появится в общем списке")
    from services.batch_voting import run_batch
    async with voting_lock:
        voting_in_progress = True
        try:
            await run_batch(client, [acc], is_cancelled=lambda: voting_cancel_requested,
                            initiator=callback.from_user.id, manual=True)
        finally:
            voting_in_progress = False
            _release_file_vote_lock(file_lock)

async def handle_admin_user_check_account_callback(client: Client, callback: CallbackQuery):
    """Start check vote process for a specific account from admin user details menu"""
    parts = callback.data.split("_")
    acc_id = int(parts[3])
    target_tg_id = int(parts[4])
    acc = get_account(acc_id)
    if not acc:
        await callback.answer("Аккаунт не найден", show_alert=True)
        return
    
    await callback.message.edit_text(
        f"🔍 **Проверка голосов для {acc['nickname'] or acc['email']}...**\n\n"
        f"Пожалуйста, подождите...",
        parse_mode=ParseMode.MARKDOWN
    )
    await callback.answer()

    res = await asyncio.to_thread(sync_check_admin_vote, acc)
    await _publish_manual_check(client, acc, res)

    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("◀ Назад к юзеру", callback_data=f"adm_usr_det_{target_tg_id}")
    ]])

    text = _build_admin_vote_check_text(acc, res)
    await callback.message.edit_text(text, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)

async def handle_admin_user_screenshot_account_callback(client: Client, callback: CallbackQuery):
    """Start screenshot creation for a specific account from admin user details menu"""
    parts = callback.data.split("_")
    acc_id = int(parts[3])
    target_tg_id = int(parts[4])
    acc = get_account(acc_id)
    if not acc:
        await callback.answer("Аккаунт не найден", show_alert=True)
        return
    
    await callback.message.edit_text(
        f"📸 **Создание скриншота для {acc['nickname'] or acc['email']}...**\n\n"
        f"Пожалуйста, подождите (~20-30 секунд)...",
        parse_mode=ParseMode.MARKDOWN
    )
    await callback.answer()

    res = await asyncio.to_thread(sync_run_screenshot_for_account, acc, acc_id)
    
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("◀ Назад к юзеру", callback_data=f"adm_usr_det_{target_tg_id}")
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

async def handle_callback(client: Client, callback: CallbackQuery):
    data = callback.data
    user_id = callback.from_user.id

    # Clear pending text input states upon navigation
    clear_user_navigation_state(user_id)
    if not data.startswith('vote_report:'):
        from db.models import get_db
        stored_report = get_db().execute('SELECT 1 FROM report_messages WHERE chat_id=? AND message_id=?',
                                          (callback.message.chat.id, callback.message.id)).fetchone()
        if stored_report:
            # Навигация открывает отдельное меню и не превращает общий список в экран настроек.
            callback.message = await client.send_message(callback.message.chat.id, 'Открываю меню…')
    if data.startswith('operations_'):
        from bot.operations import operations_callback
        await operations_callback(client, callback)
        return
    if data.startswith('vote_report:'):
        from bot.vote_reports import handle_report_callback
        await handle_report_callback(client, callback)
        return
    if data.startswith('admin_accounts:'):
        if await is_admin_user(user_id):
            await show_admin_accounts(client, callback)
        else:
            await callback.answer('Доступно только администратору', show_alert=True)
        return
    if data.startswith("shoot_acc_"):
        try:
            acc_id = int(data.split("_")[-1])
            await run_screenshot_for_account(client, callback, acc_id)
        except Exception as e:
            logger.error(f'Ошибка кнопки скриншота: {e}')
            await callback.answer("Ошибка при обработке скриншота", show_alert=True)
        return
    if data.startswith("activate_acc_"):
        try:
            acc_id = int(data.split("_")[-1])
            from db.models import get_db
            acc = get_account(acc_id)
            if acc:
                if acc.get("owner_tg_id") == user_id or await is_admin_user(user_id):
                    conn = get_db()
                    conn.execute("UPDATE accounts SET status='active', last_vote=NULL, next_vote_allowed=NULL WHERE id=?", (acc_id,))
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
            logger.error(f'Ошибка активации аккаунта: {e}')
            await callback.answer("Ошибка активации аккаунта", show_alert=True)
        return

    # Promo-related public callbacks
    if data.startswith("promo_del_") and not data.startswith("promo_del_code_") and data != "promo_del_nick_menu":
        await promo_del_nick(client, callback)
        return

    # Public callbacks (any user)
    if data.startswith("user_sub_slots_") or data.startswith("user_add_promo_") or data in ("user_cabinet", "alert_account", "check_vote", "request_screenshot",
                "back_main", "help", "edit_my_account", "user_add_acc",
                "user_proxy_menu", "user_del_acc", "user_accounts_menu",
                "user_subscription", "user_votes_history",
                "user_promocodes", "promo_add_nick", "promo_del_nick_menu", "user_add_promo_menu"):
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
            "user_promocodes": user_promocodes,
            "promo_add_nick": promo_add_nick_prompt,
            "promo_del_nick_menu": promo_del_nick_menu,
            "user_add_promo_menu": user_add_promo_menu,
        }
        handler = handlers.get(data)
        if data.startswith("user_sub_slots_"):
            handler = user_subscription
        elif data.startswith("user_add_promo_") and data != "user_add_promo_menu":
            handler = user_add_promo_prompt
        if handler:
            await handler(client, callback)
        return
    if data.startswith("buy_plan_"):

        # FIX: buy_plan_checkout was never defined; stub prevents NameError
        logger.warning(f'buy_plan_* callback received but not implemented: {data!r}')
        await callback.answer("Покупка тарифа в разработке. Используйте '💳 Купить подписку'.", show_alert=True)
        return
    if data.startswith("submit_receipt_"):
        await prompt_submit_receipt(client, callback)
        return

    # Admin-only callbacks
    if not await is_admin_user(user_id):
        await callback.answer("⛔ Доступ только администратору", show_alert=True)
        return

    # Promo-related admin callbacks
    if data == "admin_promocodes":
        await admin_promocodes(client, callback)
        return
    elif data == "promo_run_activation":
        await promo_run_activation_cb(client, callback)
        return
    elif data == "promo_super_puck":
        await promo_run_super_puck_cb(client, callback)
        return
    elif data == "promo_clear_today":
        await promo_clear_today_cb(client, callback)
        return
    elif data == "promo_stop_activation":
        await promo_stop_activation_cb(client, callback)
        return
    elif data == "promo_scan_prompt":
        await promo_scan_prompt(client, callback)
        return
    elif data.startswith("promo_set_link_"):
        await promo_set_link_prompt(client, callback)
        return
    elif data.startswith("promo_run_prompt_"):
        await admin_add_promo_prompt(client, callback)
        return
    elif data.startswith("promo_confirm_ocr_"):
        await promo_confirm_ocr_run(client, callback)
        return
    elif data.startswith("promo_del_code_"):
        await promo_del_code_cb(client, callback)
        return
    elif data == "promo_test_discord":
        await promo_test_discord_cb(client, callback)
        return
    elif data == "promo_sync_guild_post":
        await promo_sync_guild_post_cb(client, callback)
        return
    elif data == "promo_schedule_menu":
        await promo_schedule_menu_cb(client, callback)
        return
    elif data == "promo_schedule_toggle":
        await promo_schedule_toggle_cb(client, callback)
        return
    elif data == "promo_schedule_set_time":
        await promo_schedule_set_time_cb(client, callback)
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
    if data.startswith("adm_usr_voteacc_"):
        await handle_admin_user_vote_account_callback(client, callback)
        return
    if data.startswith("adm_usr_chkacc_"):
        await handle_admin_user_check_account_callback(client, callback)
        return
    if data.startswith("adm_usr_scracc_"):
        await handle_admin_user_screenshot_account_callback(client, callback)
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
        "confirm_stop_voting": confirm_stop_voting,
        "reset_voting": reset_voting,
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
            logger.warning(f'Не удалось заменить сообщение личного кабинета: {e}')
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
    accounts = get_user_accounts(user_id)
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
        from datetime import datetime
        conn = get_db()
        today_iso = get_now().strftime("%Y-%m-%d")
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
                    dt = datetime.fromisoformat(str(vote["voted_at"]).replace(" ", "T"))
                    if dt.tzinfo is not None:
                        import pytz
                        dt = dt.astimezone(pytz.timezone("Europe/Moscow"))
                    vote_date_str = dt.strftime("%Y-%m-%d")
                except Exception:
                    vote_date_str = vote["voted_at"].replace("T", " ").split(" ")[0]
                is_today = (vote_date_str == today_iso)
            if is_today and vote:
                if vote["already_voted"]:
                    daily_status = "✅ Засчитан (уже голосовал)"
                elif vote["confirmed"]:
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

def _friendly_vote_check_error(error: str) -> str:
    """Сократить техническое исключение до понятного русского сообщения."""
    text = " ".join(str(error or "").split())
    lower = text.casefold()
    if any(marker in lower for marker in (
        "session not created", "chrome failed to start", "chrome not reachable",
    )):
        return "не удалось запустить Chromium"
    if any(marker in lower for marker in (
        "invalid session id", "maxretryerror", "connection refused",
        "httpconnectionpool(host='localhost'", "no such window",
    )):
        return "браузер завершился во время проверки"
    if any(marker in lower for marker in (
        "timeout", "timed out", "ошибка сети", "net::err_", "прокси",
    )):
        return "ошибка сети или медленный прокси"
    text = re.sub(r"https?://\S+", "", text).strip(" -—:;`")
    return text[:120] or "неизвестная техническая ошибка"


def _is_account_vote_check_error(error: str) -> bool:
    """Отличить явную ошибку аккаунта от временного сбоя браузера/сети."""
    lower = (error or "").casefold()
    return any(marker in lower for marker in (
        "неверн", "неправильн", "wrong password", "invalid password",
        "забанен", "banned", "не активирован", "не подтвержден",
    ))


def _format_vote_history_details(history_rows: list[dict], limit: int = 5) -> str:
    """Показать последние строки истории, включая прошлые даты."""
    if not history_rows:
        return "История голосов на сайте пуста."
    return "\n\n".join(
        f"`{idx}.` **{row['date_text']}** | IP: `{row['ip']}`\n"
        f"   Ник: `{row['nickname']}` | Голосов: `{row['votes']}` | "
        f"Статус: `{row['status'] or 'активен'}`"
        for idx, row in enumerate(history_rows[:limit], 1)
    )


def _build_admin_vote_check_text(acc: dict, result: dict) -> str:
    """Сформировать короткий итог без длинного исключения Selenium."""
    account = acc.get("email", "")
    if result.get("success"):
        return (
            f"✅ **Результат проверки {account}:**\n\n"
            f"{result.get('details', '')}\n\nБаза данных обновлена."
        )

    if result.get("status") == "not_found":
        title = "⏳ Голос пока не найден"
    elif result.get("technical_error"):
        title = "⚠️ Техническая ошибка проверки"
    else:
        title = "❌ Ошибка аккаунта"
    history = result.get("details", "")
    history_block = f"\n\n**Последние записи истории:**\n{history}" if history else ""
    return f"{title} для `{account}`\n\n{result.get('error', '')}{history_block}"


def _sync_check_vote_history(acc: dict, include_history: bool = False) -> dict:
    """Единая проверка сегодняшнего голоса и прошлой истории `/users/votes`."""
    from engine.voter import VoteEngine
    from db.models import get_db, confirm_vote, add_vote, mark_vote_not_found, release_proxy
    from utils.proxy import resolve_and_verify_proxy
    from utils.mmotop_history import parse_vote_history_rows, match_votes_to_history, history_row_is_accepted, history_row_matches_server

    result = {
        "success": False,
        "error": "",
        "details": "",
        "newly_confirmed": False,
        "status": "technical_error",
        "technical_error": False,
        "history_rows": [],
        "updated_days": set(),
    }
    started_day = get_now().date()
    proxy = ""
    if config.USE_PROXY:
        proxy = resolve_and_verify_proxy(acc.get("proxy", ""), force_check=True)
        if not proxy:
            result["error"] = "нет доступных рабочих прокси"
            result["technical_error"] = True
            return result

    engine = VoteEngine(server_id=acc.get("server_id", ""))
    try:
        engine._create_browser(proxy=proxy, email=acc.get("email", ""))
        logged_in = engine.login(acc["email"], acc["password"])
        if not logged_in:
            login_error = engine.last_login_error or "не удалось войти"
            result["error"] = _friendly_vote_check_error(login_error)
            if _is_account_vote_check_error(login_error):
                result["status"] = "account_error"
            else:
                result["technical_error"] = True
            return result
        loaded = engine._safe_get(f"{config.MMOTOP_URL}/users/votes")
        if not loaded:
            result["error"] = "не удалось открыть историю голосов"
            result["technical_error"] = True
            return result

        engine._random_delay(2, 3)
        history_rows = parse_vote_history_rows(engine.page.content())
        result["history_rows"] = history_rows
        if include_history:
            result["details"] = _format_vote_history_details(history_rows)
        from datetime import timedelta
        today_db = started_day.isoformat()
        today_site = started_day.strftime("%d-%m-%Y")
        yesterday_db = (started_day - timedelta(days=1)).isoformat()
        conn = get_db()
        pending = [
            dict(row) for row in conn.execute(
                """
                SELECT * FROM votes
                WHERE account_id=? AND date(voted_at) IN (?,?) AND confirmed=0
                  AND IFNULL(already_voted, 0)=0
                  AND status IN ('submitted', 'uncertain')
                ORDER BY voted_at, id
                """,
                (acc["id"], yesterday_db, today_db),
            ).fetchall()
        ]
        matches = match_votes_to_history(pending, history_rows)
        for vote in pending:
            if vote["id"] in matches:
                if confirm_vote(vote["id"], matches[vote["id"]]):
                    result["newly_confirmed"] = True
            else:
                mark_vote_not_found(vote["id"])
            result['updated_days'].add(vote['voted_at'][:10])

        expected_nick = (acc.get("nickname") or "").strip().casefold()
        today_rows = [
            row for row in history_rows
            if row.get("date") == today_site and history_row_is_accepted(row)
            and history_row_matches_server(row, acc.get('server_id') or config.SERVER_ID)
            and (not expected_nick or (row.get("nickname") or "").strip().casefold() == expected_nick)
        ]
        if today_rows:
            first_row = today_rows[0]
            confirmed_row = conn.execute(
                """
                SELECT id FROM votes
                WHERE account_id=? AND date(voted_at)=?
                  AND (confirmed=1 OR IFNULL(already_voted, 0)=1)
                ORDER BY id DESC LIMIT 1
                """,
                (acc["id"], today_db),
            ).fetchone()
            if not confirmed_row:
                vote_id = add_vote(
                    acc["id"], acc.get("server_id") or config.SERVER_ID,
                    first_row.get("nickname") or acc.get("nickname", ""),
                    already_voted=True, exit_ip=first_row.get("ip", ""),
                )
                if not confirm_vote(vote_id, first_row):
                    raise RuntimeError("не удалось подтвердить найденный голос в базе данных")
                result["newly_confirmed"] = True
            conn.execute(
                "UPDATE accounts SET last_vote=?, status='active' WHERE id=?",
                (get_now().isoformat(), acc["id"]),
            )
            conn.commit()
            result["success"] = True
            result["status"] = "confirmed"
            result['updated_days'].add(today_db)
            if include_history:
                result["details"] = (
                    "✅ Голос за сегодня найден и подтверждён в базе.\n\n"
                    + result["details"]
                )
            else:
                result["details"] = (
                    f"✅ **{acc.get('nickname') or acc['email']}**: голос найден в истории MMOTOP. "
                    f"IP: `{first_row.get('ip', '')}`"
                )
        else:
            result["status"] = "not_found"
            result["error"] = f"голос за сегодня ({today_site}) пока не появился в истории MMOTOP"
            if any(vote['id'] in matches and vote['voted_at'][:10] == yesterday_db for vote in pending):
                result['error'] += f'. Отправка за {(started_day-timedelta(days=1)):%d.%m} найдена в истории'
    except Exception as e:
        logger.exception('Техническая ошибка проверки истории MMOTOP для %s', acc.get("email", ""))
        from db.models import defer_vote_check
        conn = get_db()
        for vote in conn.execute("SELECT id FROM votes WHERE account_id=? AND confirmed=0 "
                                 "AND status IN ('submitted','uncertain')", (acc['id'],)).fetchall():
            defer_vote_check(vote['id'], 'Техническая ошибка чтения истории; отправка сохранена')
        result["status"] = "technical_error"
        result["technical_error"] = True
        result["error"] = _friendly_vote_check_error(str(e))
    finally:
        engine.close()
        if proxy:
            try:
                release_proxy(proxy)
            except Exception as release_error:
                logger.warning(f'Не удалось освободить прокси проверки: {release_error}')
        from db.models import close_db
        close_db()
    return result


def sync_check_user_vote(acc: dict) -> dict:
    return _sync_check_vote_history(acc, include_history=False)


async def _publish_manual_check(client, account, result, force=False):
    from bot.vote_reports import publish_vote_updates
    days = set(result.get('updated_days') or ())
    days.add(get_now().date().isoformat())
    for day in sorted(days):
        await publish_vote_updates(client, [account], force=force, day=day)


def _previous_vote_waits(conn, account_id, day):
    return conn.execute("SELECT 1 FROM votes WHERE account_id=? AND date(voted_at)=date(?, '-1 day') "
                        "AND status IN ('submitted','uncertain') LIMIT 1", (account_id, day)).fetchone() is not None


def sync_run_screenshot_for_account(acc: dict, acc_id: int) -> dict:
    from engine.voter import VoteEngine
    from utils.proxy import resolve_and_verify_proxy
    from db.models import release_proxy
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
        engine._create_browser(proxy=proxy)
        login_success = False
        try:
            login_success = engine.login(acc["email"], acc["password"])
        except Exception as lex:
            logger.error(f'Ошибка входа при получении скриншота: {lex}')
        result["login_success"] = login_success
        if login_success:
            engine.page.goto(f"{config.MMOTOP_URL}/users/votes")
            engine._random_delay(4, 6)
            filename = f"votes_page_{acc_id}_{ts}.png"
            filepath = os.path.join("screenshots", filename)
            os.makedirs("screenshots", exist_ok=True)
            engine.page.screenshot(path=filepath)
            result["success"] = True
            result["filepath"] = filepath
        else:
            filepath = ""
            if engine.page:
                try:
                    filename = f"login_failed_{acc_id}_{ts}.png"
                    filepath = os.path.join("screenshots", filename)
                    os.makedirs("screenshots", exist_ok=True)
                    engine.page.screenshot(path=filepath)
                except Exception as sex:
                    logger.error(f'Не удалось сохранить скриншот ошибки входа: {sex}')
            result["filepath"] = filepath
            result["error"] = engine.last_login_error or "Не удалось авторизоваться"
    except Exception as e:
        result["error"] = str(e)[:150]
    finally:
        try:
            engine.close()
        finally:
            if proxy:
                try:
                    release_proxy(proxy)
                except Exception as release_error:
                    logger.warning(f'Не удалось освободить прокси скриншота: {release_error}')
            from db.models import close_db
            close_db()
    return result

async def check_user_vote(client: Client, callback: CallbackQuery):
    """Check vote status on mmotop.ru/users/votes for user's accounts"""
    user_id = callback.from_user.id
    accounts = get_user_accounts(user_id)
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
    from db.models import get_db, get_now
    conn = get_db()
    started_day = get_now().date()
    today_str = started_day.isoformat()
    for acc in accounts:
        vote = conn.execute(
            "SELECT * FROM votes WHERE account_id=? AND date(voted_at)=? ORDER BY id DESC LIMIT 1",
            (acc["id"], today_str)
        ).fetchone()
        
        previous = _previous_vote_waits(conn, acc['id'], today_str)
        if vote and not previous:
            if vote["confirmed"]:
                results.append(f"✅ **{acc['nickname'] or acc['email']}**: голос **засчитан** на сайте! (Ник в игре: `{acc.get('nickname', '')}`)")
                continue
            elif vote["already_voted"]:
                results.append(f"✅ **{acc['nickname'] or acc['email']}**: голос засчитан как **уже проголосовавший** (Ник: `{acc.get('nickname', '')}`)")
                continue
        elif not vote and not previous:
            results.append(f"⚪ **{acc['nickname'] or acc['email']}**: сегодня голосование еще не запускалось.")
            continue
            
        res = await asyncio.to_thread(sync_check_user_vote, acc)
        await _publish_manual_check(client, acc, res)
        if res["success"]:
            results.append(res["details"])
        elif res.get("status") == "not_found":
            results.append(f"⏳ **{acc['nickname'] or acc['email']}**: {res['error']}")
        elif res.get("technical_error"):
            results.append(f"⚠️ **{acc['nickname'] or acc['email']}**: техническая ошибка — {res['error']}")
        else:
            results.append(f"❌ **{acc['nickname'] or acc['email']}**: ошибка аккаунта — {res['error']}")
    text = "📋 **Результаты проверки:**\n\n" + "\n".join(results)
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("◀ В личный кабинет", callback_data="user_cabinet")],
    ])
    await callback.message.edit_text(text[:4000], reply_markup=keyboard,
                                      parse_mode=ParseMode.MARKDOWN)

async def request_user_screenshot(client: Client, callback: CallbackQuery):
    """Show a menu of accounts to choose which one to make a screenshot for"""
    user_id = callback.from_user.id
    accounts = get_user_accounts(user_id)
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
    accounts = get_user_accounts(user_id)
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
    accounts = get_user_accounts(user_id)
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
    clear_user_navigation_state(user_id)
    set_pending_state('waiting_add_account', user_id, '1')
    text = (
        "➕ **Добавление нового аккаунта MMOTOP**\n\n"
        "Отправьте мне сообщение в формате:\n"
        "`почта_mmotop:пароль_mmotop:ЛОГИН_ИЗ_ИГРЫ`\n\n"
        "**Где:**\n"
        "• `почта_mmotop` — почта от вашего аккаунта MMOTOP\n"
        "• `пароль_mmotop` — пароль от вашего аккаунта MMOTOP\n"
        "• `ЛОГИН_ИЗ_ИГРЫ` — имя вашего персонажа (игровой ник), за которого бот будет голосовать\n\n"
        "**Пример:**\n"
        "`player@example.com:пароль123:МойПерсонаж`"
    )
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("◀ В личный кабинет", callback_data="user_cabinet")
    ]])
    await callback.message.edit_text(text, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)
    await callback.answer()

async def prompt_user_proxy_menu(client: Client, callback: CallbackQuery):
    """Prompt user to set proxy for their accounts"""
    user_id = callback.from_user.id
    accounts = get_user_accounts(user_id)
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
        "\n**Чтобы привязать/изменить прокси для конкретного аккаунта, отправьте (HTTP/HTTPS/SOCKS5):**\n"
        "`НОМЕР:4:прокси`\n"
        "*(Например: `1:4:http://user:pass@12.34.56.78:8080`)*\n\n"
        "**Чтобы сбросить прокси и использовать бесплатные:**\n"
        "`НОМЕР:4:delete`\n\n"
        "**Чтобы загрузить прокси списком (каждый с новой строки):**\n"
        "Отправьте список прокси, и они автоматически распределятся по вашим аккаунтам по порядку.\n"
        "*(Пример списка:\n"
        "`http://user:pass@1.1.1.1:8080`\n"
        "`http://user:pass@2.2.2.2:8080`)*"
    )
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("◀ В личный кабинет", callback_data="user_cabinet")
    ]])
    await callback.message.edit_text(text, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)
    await callback.answer()

async def prompt_user_delete_account(client: Client, callback: CallbackQuery):
    """Prompt user to delete one of their accounts"""
    user_id = callback.from_user.id
    accounts = get_user_accounts(user_id)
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
    accounts = get_user_accounts(user_id)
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
        "• `1:4:http://user:pass@1.2.3.4:8080` или `1:4:socks5://user:pass@1.2.3.4:1080` — привяжет личный прокси\n"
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
        user_accounts = get_user_accounts(user_id)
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
                if assign_proxy_to_account(acc["id"], p_str):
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
    user_accounts = get_user_accounts(user_id)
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
                    "❌ **Неверный формат прокси.** Поддерживаются HTTP, HTTPS и SOCKS5.\n"
                    "Примеры правильных форматов:\n"
                    "• `socks5://user:pass@ip:port`\n"
                    "• `http://user:pass@ip:port`\n"
                    "• `https://user:pass@ip:port`\n"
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
    global voting_in_progress
    vote_time = get_setting("daily_vote_time", "01:00")
    text = (
        f"⚡ **Панель Администратора MMOVote**\n\n"
        f"{admin_vote_summary(callback.from_user.id)}\n\n"
        f"⚙️ **Режим работы:**\n"
        f"├ 🚦 Статус: {'🔴 Идёт голосование...' if voting_in_progress else '🟢 В режиме ожидания'}\n"
        f"└ ⏰ Автоголосование: `{vote_time}` МСК"
    )
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("📋 Голосование сегодня", callback_data="operations_report"),
         InlineKeyboardButton("🧰 Состояние сервиса", callback_data="operations_status")],
        [InlineKeyboardButton("▶ Запустить" if not voting_in_progress else "⏹ Остановить",
                              callback_data="start_voting" if not voting_in_progress else "stop_voting")],
        [InlineKeyboardButton("🔄 Сбросить", callback_data="reset_voting")],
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
    page_size = 8
    pages = max(1, (len(accounts) + page_size - 1) // page_size)
    try:
        page = int(callback.data.split(':')[1]) if ':' in callback.data else 0
    except (ValueError, IndexError):
        page = 0
    page = max(0, min(page, pages - 1))
    text = f"📋 **Все аккаунты:** `{len(accounts)}` · страница {page+1}/{pages}\n\n"
    start = page * page_size + 1
    for idx, acc in enumerate(accounts[page*page_size:(page+1)*page_size], start=start):
        text += f"**№{idx}** · владелец `{acc['owner_tg_id']}`\n" + make_account_text(acc)
    navigation = []
    if page:
        navigation.append(InlineKeyboardButton('◀', callback_data=f'admin_accounts:{page-1}'))
    if page + 1 < pages:
        navigation.append(InlineKeyboardButton('▶', callback_data=f'admin_accounts:{page+1}'))
    keyboard = InlineKeyboardMarkup([
        *([navigation] if navigation else []),
        [InlineKeyboardButton("➕ Добавить", callback_data="add_account"),
         InlineKeyboardButton("🗑 Удалить", callback_data="delete_account")],
        [InlineKeyboardButton("✏️ Редактировать", callback_data="edit_account")],
        [InlineKeyboardButton("🔍 Проверить голос", callback_data="admin_check_vote_list"),
         InlineKeyboardButton("📸 Скриншот ЛК", callback_data="admin_screenshot_lk_list")],
        [InlineKeyboardButton("🔄 Сбросить ошибки", callback_data="reset_accounts_status"),
         InlineKeyboardButton("🔥 Полный сброс всех", callback_data="force_reset_all_accounts")],
        [InlineKeyboardButton("◀ Назад", callback_data="admin_panel")],
    ])
    await callback.message.edit_text(text, reply_markup=keyboard,
                                      parse_mode=ParseMode.MARKDOWN)
    await callback.answer()

async def show_admin_proxies(client: Client, callback: CallbackQuery):
    from db.models import get_db
    from services.proxy_pool import AUTO_PROXY_STORAGE_LIMIT

    counts = dict(get_db().execute("SELECT status, COUNT(*) FROM proxies GROUP BY status"))
    total = sum(counts.values())
    text = "🔌 **Управление прокси MMOVote**\n\n"
    if total:
        text += f"📈 **Статистика прокси:**\n"
        text += f"├ Всего: `{total}`\n"
        text += f"├ ✅ Работает: `{counts.get('working', 0)}`\n"
        text += f"├ ❌ Не работает: `{counts.get('failed', 0)}`\n"
        text += f"└ ❓ Не проверено: `{counts.get('untested', 0)}`\n\n"
    else:
        text += "❌ В базе данных пока нет прокси.\n\n"
    text += (
        f"Автосбор добавляет адреса, пока в базе меньше {AUTO_PROXY_STORAGE_LIMIT}. "
        f"Ручная проверка берёт до {_PROXY_ADMIN_CHECK_LIMIT} адресов за раз.\n\n"
        "📋 **Форматы добавления (HTTP / HTTPS / SOCKS5, каждый с новой строки):**\n"
        "• `socks5://user:pass@host:port`\n"
        "• `http://user:pass@host:port`\n"
        "• `https://user:pass@host:port`\n"
        "• `host:port` (без схемы)\n\n"
        "Вы можете привязать прокси к конкретному аккаунту в разделе «📋 Аккаунты»."
    )
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ Добавить прокси", callback_data="add_proxy"),
         InlineKeyboardButton("🌍 Спарсить бесплатные", callback_data="prompt_scrape_sources")],
        [InlineKeyboardButton("🔄 Проверить новые", callback_data="check_new_proxies"),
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
        [InlineKeyboardButton("🌍 Geonode & others (SOCKS5 + HTTP)", callback_data="scrape_src_geonode")],
        [InlineKeyboardButton("🐙 GitHub Lists (SOCKS5 + HTTP)", callback_data="scrape_src_github")],
        [InlineKeyboardButton("🌍 GoLogin (geoxy.io SOCKS5/HTTP)", callback_data="scrape_src_gologin")],
        [InlineKeyboardButton("🔥 Спарсить всё (All)", callback_data="scrape_src_all")],
        [InlineKeyboardButton("◀ Назад в прокси", callback_data="admin_proxies")],
    ])
    await callback.message.edit_text(
        "🌍 **Выбор источника для сбора прокси**\n\n"
        "Выберите, с какого ресурса собрать бесплатные прокси (SOCKS5 + HTTP/HTTPS):\n\n"
        "1. **Geonode & others**: Geonode API + TheSpeedX + ProxyScrape v3 + monosans.\n"
        "2. **GitHub Lists**: monosans + TheSpeedX + ProxyScrape v4 + jetkai + ShiftyTR (SOCKS5 + HTTP). "
        "Прокси из этих репозиториев проверяются перед публикацией.\n"
        "3. **GoLogin (geoxy.io)**: бесплатный пул GoLogin (SOCKS5/HTTP/HTTPS).\n"
        "4. **Спарсить всё**: все источники одновременно.",
        reply_markup=keyboard,
        parse_mode=ParseMode.MARKDOWN
    )
    await callback.answer()

async def handle_scrape_proxies_by_src(client: Client, callback: CallbackQuery):
    """Scrape free proxies from selected source"""
    source = callback.data.split("_")[-1]  # geonode, gologin, github, all
    source_names = {
        "geonode": "Geonode + TheSpeedX + ProxyScrape v3 (SOCKS5/HTTP)",
        "gologin": "GoLogin (geoxy.io SOCKS5/HTTP)",
        "github": "GitHub Lists (monosans + TheSpeedX + ProxyScrape v4 + jetkai + ShiftyTR)",
        "all": "все источники (Geonode + GitHub + GoLogin)"
    }
    await callback.message.edit_text(
        f"🌍 **Сбор бесплатных прокси...**\n\n"
        f"Идет парсинг: {source_names.get(source, source)}...\n"
        f"⏳ Это может занять 15–30 секунд.",
        parse_mode=ParseMode.MARKDOWN
    )
    await callback.answer()
    from utils.proxy import scrape_geonode_proxies, scrape_gologin_proxies, scrape_github_lists, import_proxies_from_text
    proxies = []
    if source == "geonode":
        proxies = scrape_geonode_proxies()
    elif source == "gologin":
        proxies = scrape_gologin_proxies()
    elif source == "github":
        proxies = scrape_github_lists()
    elif source == "all":
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as ex:
            f_geo = ex.submit(scrape_geonode_proxies)
            f_git = ex.submit(scrape_github_lists)
            f_gol = ex.submit(scrape_gologin_proxies)
            geo = f_geo.result(timeout=60)
            git = f_git.result(timeout=60)
            gol = f_gol.result(timeout=60)
        proxies = list(set(geo + git + gol))
    if proxies:
        import random
        random.shuffle(proxies)
        proxies = proxies[:500]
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

_PROXY_ADMIN_CHECK_LIMIT = 50
_proxy_admin_check_lock = asyncio.Lock()


async def handle_check_all_proxies(client: Client, callback: CallbackQuery):
    """Проверяет небольшую порцию и сохраняет результаты без удаления адресов."""
    from concurrent.futures import ThreadPoolExecutor
    from db.models import close_db, get_db

    if _proxy_admin_check_lock.locked():
        await callback.answer("Проверка прокси уже выполняется.", show_alert=True)
        return

    async with _proxy_admin_check_lock:
        await callback.answer()
        status = "working" if callback.data == "check_working_proxies" else "untested"
        proxies = get_db().execute(
            "SELECT id, proxy FROM proxies WHERE status=? AND type IN ('http','https') AND "
            "(reserved_until IS NULL OR datetime(reserved_until)<=datetime(?)) ORDER BY last_checked, id LIMIT ?",
            (status, get_now().isoformat(), _PROXY_ADMIN_CHECK_LIMIT),
        ).fetchall()
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("🔌 К прокси", callback_data="admin_proxies")],
            [InlineKeyboardButton("◀ Назад", callback_data="admin_panel")],
        ])
        if not proxies:
            await callback.message.edit_text(
                "🔌 Нет доступных прокси для этой проверки.", reply_markup=keyboard,
            )
            return

        await callback.message.edit_text(f"🔄 Проверяю прокси. В этой порции {len(proxies)} адресов.")

        def check(proxy):
            try:
                return check_proxy(proxy["proxy"], timeout=5, update_db=False)
            except Exception as error:
                logger.warning("Не выполнена проверка прокси №%s (%s)", proxy["id"], type(error).__name__)
                return None
            finally:
                close_db()

        def check_batch():
            working = failed = errors = 0
            try:
                with ThreadPoolExecutor(max_workers=15) as executor:
                    for proxy, result in zip(proxies, executor.map(check, proxies)):
                        if result is None:
                            errors += 1
                            continue
                        is_ok, ms, _, _ = result
                        update_proxy_status(proxy["id"], "working" if is_ok else "failed", ms)
                        working += int(is_ok)
                        failed += int(not is_ok)
                return working, failed, errors
            finally:
                close_db()

        try:
            working, failed, errors = await asyncio.to_thread(check_batch)
            text = (
                "🔄 Проверка прокси завершена.\n\n"
                f"📋 Проверено {working + failed} из {len(proxies)}\n"
                f"✅ Работают {working}\n"
                f"❌ Не ответили {failed}\n"
                f"⚠️ Сбой проверки {errors}"
            )
        except Exception as error:
            logger.exception("Не завершилась ручная проверка прокси (%s)", type(error).__name__)
            text = "⚠️ Проверка прокси остановлена из-за сбоя. Уже сохранённые результаты доступны в меню."
        try:
            await callback.message.edit_text(text, reply_markup=keyboard)
        except Exception:
            await client.send_message(callback.message.chat.id, text, reply_markup=keyboard)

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
    from bot.manual_vote_status import remember_start
    started_day = get_now().date()
    global voting_in_progress, voting_results, voting_file_lock_fd, voting_cancel_requested, _voting_task
    if voting_in_progress or voting_lock.locked() or (_voting_task is not None and not _voting_task.done()):
        await callback.answer("⚠️ Голосование уже запущено!", show_alert=True)
        return
    voting_cancel_requested = False
    accounts = get_active_accounts(ignore_backoff=True)
    if not accounts:
        await callback.answer("❌ Нет активных аккаунтов для голосования", show_alert=True)
        return
    chat_id = callback.message.chat.id
    message_id = callback.message.id
    voting_file_lock_fd = _try_acquire_file_vote_lock()
    if voting_file_lock_fd is None:
        await callback.answer("\u26a0\ufe0f \u0414\u0440\u0443\u0433\u043e\u0439 \u043f\u0440\u043e\u0446\u0435\u0441\u0441 \u0443\u0436\u0435 \u0433\u043e\u043b\u043e\u0441\u0443\u0435\u0442.", show_alert=True)
        return
    voting_in_progress = True
    voting_results = []
    try:
        remember_start(chat_id, message_id, len(accounts))
        _voting_task = asyncio.create_task(run_voting_async(client, chat_id, accounts, message_id, started_day))
    except Exception:
        voting_in_progress = False
        _release_file_vote_lock(voting_file_lock_fd)
        voting_file_lock_fd = None
        logger.exception("Не удалось зарегистрировать ручной запуск")
        await callback.answer("Не удалось запустить голосование", show_alert=True)
        return
    try:
        await asyncio.wait_for(callback.answer(), timeout=6)
    except Exception:
        logger.warning("Telegram не подтвердил нажатие кнопки ручного запуска")

async def run_voting_async(client: Client, chat_id: int, accounts: list, message_id, started_day):
    from bot.manual_vote_status import finish_status, render_result, update_status

    global voting_in_progress, voting_file_lock_fd
    total = len(accounts)
    async def progress(processed):
        await update_status(client, chat_id, message_id,
                            f"⏳ Ручной запуск\nОбработано аккаунтов: {processed} из {total}.",
                            running=True)

    try:
        async with voting_lock:
            if config.USE_PROXY and not voting_cancel_requested:
                from services.proxy_pool import prepare_proxy_pool, safe_group_count
                needed_groups = max(total + 15, 60)
                safe_now = safe_group_count(config.PROXY_READY_MAX_AGE_MINUTES)
                if safe_now < needed_groups:
                    await update_status(
                        client, chat_id, message_id,
                        f"⏳ Ручной запуск\nПодготавливаю пул прокси для {total} акк. (готово: {safe_now}/{needed_groups})…",
                        running=True,
                    )
                    prep_timeout = config.PROXY_PREPARE_TIMEOUT
                    prep_res = await asyncio.to_thread(
                        prepare_proxy_pool,
                        total,
                        cancelled=lambda: voting_cancel_requested,
                        target_override=needed_groups,
                        timeout_override=prep_timeout,
                        force_refresh=(safe_now < total),
                    )
                    set_setting("last_proxy_pool_prepare", get_now().isoformat())
                    logger.info(
                        "Подготовка прокси перед ручным запуском: проверено %s, безопасных групп %s",
                        prep_res["checked"], prep_res["safe"],
                    )
            if voting_cancel_requested:
                text = render_result(total, [], cancelled=True)
            else:
                await progress(0)
                results = await _run_voting_impl(client, chat_id, accounts, progress)
                text = render_result(total, results, cancelled=voting_cancel_requested)
    except Exception:
        logger.exception("Не удалось завершить ручной запуск")
        text = "❌ Ручной запуск завершился технической ошибкой. Проверьте общий список голосов."
    finally:
        voting_in_progress = False
        _release_file_vote_lock(voting_file_lock_fd)
        voting_file_lock_fd = None
    logger.info("Итог ручного запуска: %s", " | ".join(text.splitlines()))
    await finish_status(client, chat_id, message_id, text)

async def _run_voting_impl(client: Client, chat_id: int, accounts: list, on_progress=None):
    """Ручной запуск использует тот же отчёт и правила, что расписание."""
    global voting_results
    from services.batch_voting import run_batch
    voting_results = await run_batch(client, accounts,
                                     is_cancelled=lambda: voting_cancel_requested,
                                     initiator=chat_id, on_progress=on_progress, manual=True)
    return voting_results

async def stop_voting(client: Client, callback: CallbackQuery):
    global voting_in_progress
    if not voting_in_progress:
        await callback.answer("Не запущено", show_alert=True)
        return
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("⚠️ Да, остановить", callback_data="confirm_stop_voting")],
        [InlineKeyboardButton("◀ Нет, назад", callback_data="admin_panel")]
    ])
    await callback.message.edit_text(
        "⚠️ **Вы уверены, что хотите остановить текущее голосование?**\n\n"
        "Это немедленно прервет процесс для всех оставшихся аккаунтов.",
        reply_markup=keyboard,
        parse_mode=ParseMode.MARKDOWN
    )
    await callback.answer()

async def confirm_stop_voting(client: Client, callback: CallbackQuery):
    global voting_in_progress, voting_cancel_requested
    if not voting_in_progress:
        await callback.answer("Голосование уже завершено или не запущено", show_alert=True)
        await show_admin_panel(client, callback)
        return
    voting_cancel_requested = True
    user_id = callback.from_user.id
    first_name = callback.from_user.first_name or ""
    logger.info(f'Пользователь {user_id} ({first_name}) запросил отмену голосования.')
    
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("📊 Админ-панель", callback_data="admin_panel")],
        [InlineKeyboardButton("🏠 Главное меню", callback_data="back_main")]
    ])
    await callback.message.edit_text(
        "⏹ **Голосование останавливается...**\n\n"
        "Бот завершает текущие шаги и прерывает очередь.",
        reply_markup=keyboard,
        parse_mode=ParseMode.MARKDOWN
    )
    await callback.answer("Голосование останавливается", show_alert=True)

async def reset_voting(client: Client, callback: CallbackQuery):
    """Полный сброс состояния: ошибки аккаунтов, сегодняшние голоса, ожидания прокси и сверки."""
    global voting_in_progress, voting_cancel_requested, voting_file_lock_fd, _voting_task

    if voting_lock.locked() or (_voting_task is not None and not _voting_task.done()):
        voting_cancel_requested = True
        await callback.answer(
            "⏹ Голосование ещё завершает работу браузера. Запрошена остановка; повторите сброс после завершения.",
            show_alert=True,
        )
        return

    # Сбрасываем флаги
    voting_in_progress = False
    voting_cancel_requested = False

    # Освобождаем файловый замок если он у нас
    if voting_file_lock_fd is not None:
        _release_file_vote_lock(voting_file_lock_fd)
        voting_file_lock_fd = None

    # Сбрасываем ошибки, сегодняшние голоса, ожидания прокси/сверки и зависшие задачи
    from db.models import force_reset_all_accounts
    force_reset_all_accounts()

    # Обновляем админ-панель
    await show_admin_panel(client, callback)

    await callback.answer(
        "🔄 Сброс выполнен: ошибки, сегодняшние голоса и ожидания прокси/проверок очищены",
        show_alert=True,
    )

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
    clear_user_navigation_state(callback.from_user.id)
    set_pending_state('waiting_add_account', callback.from_user.id, '1')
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
        "🔌 **Добавление прокси (HTTP / HTTPS / SOCKS5)**\n\n"
        "Каждый с новой строки:\n"
        "`socks5://user:pass@1.2.3.4:1080`\n"
        "`http://user:pass@1.2.3.4:8080`\n"
        "`https://user:pass@5.6.7.8:8443`\n"
        "`1.2.3.4:3128`\n\n"
        "Или просто пришли файл `.txt` со списком прокси.",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("◀ Отмена", callback_data="admin_panel")
        ]]),
        parse_mode=ParseMode.MARKDOWN
    )
    await callback.answer()

async def _clean_shutdown(client: Client):
    """Cleanly stop Pyrogram client, APScheduler, and close SQLite database"""
    logger.info('Начало штатной остановки…')

    # 1. Stop Pyrogram client
    try:
        await client.stop()
        logger.info('Клиент Telegram остановлен')
    except Exception as e:
        logger.error(f'Ошибка остановки клиента Telegram: {e}')

    # 2. Stop scheduler
    try:
        import main
        if getattr(main, "scheduler", None) and main.scheduler.running:
            main.scheduler.shutdown(wait=False)
            logger.info('Планировщик остановлен')
    except Exception as e:
        logger.error(f'Ошибка остановки планировщика: {e}')

    # 3. Close SQLite thread-local connections
    try:
        from db.models import _local
        if hasattr(_local, "conn") and _local.conn is not None:
            _local.conn.close()
            _local.conn = None
            logger.info('Соединение SQLite закрыто')
    except Exception as e:
        logger.error(f'Ошибка закрытия соединения SQLite: {e}')
    await asyncio.sleep(0.5)

_bot_update_lock = asyncio.Lock()


async def update_bot_from_github(client: Client, callback: CallbackQuery):
    """Обновляет чистую рабочую копию, сохраняя локальные изменения и резервные копии."""
    if _bot_update_lock.locked():
        await callback.answer("Обновление уже проверяется", show_alert=True)
        return
    await _bot_update_lock.acquire()
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("◀ Назад", callback_data="admin_panel")
    ]])
    try:
        await callback.message.edit_text("🔄 **Проверяю возможность обновления...**", parse_mode=ParseMode.MARKDOWN)
        await callback.answer()
        project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

        async def git(*args, timeout=15):
            return await asyncio.to_thread(
                subprocess.run, ["git", *args], capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=timeout, cwd=project_root,
            )

        status = await git("--no-optional-locks", "status", "--porcelain")
        if status.returncode:
            blocked = "Не удалось проверить состояние папки проекта в Git."
        elif status.stdout.strip():
            blocked = "В папке проекта есть локальные изменения. Они сохранены."
        else:
            upstream = await git("rev-parse", "--verify", "@{upstream}")
            blocked = "У текущей ветки не настроена удалённая ветка для обновления." if upstream.returncode else ""
        if blocked:
            await callback.message.edit_text(
                f"⚠️ **Обновление остановлено.**\n{blocked}",
                reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN,
            )
            return

        docker_sock = '/var/run/docker.sock'
        if os.path.exists(docker_sock):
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

                # Проверенная папка и папка обновления должны быть одним монтированием.
                host_path = None
                for m in my_info.get("Mounts", []):
                    if m.get("Type") == "bind" and m.get("Destination") == project_root:
                        host_path = m.get("Source")
                        break
                if not host_path:
                    raise Exception("Не удалось определить путь к проекту на хосте из монтирований контейнера")
                logger.info(f'Определён путь проекта: {host_path}')
                await callback.message.edit_text(
                    f"🐳 **Обнаружен путь к проекту:** `{host_path}`\n"
                    "🔄 Загрузка Docker-образа для обновления...",
                    parse_mode=ParseMode.MARKDOWN
                )

                # Pull docker image (to make sure sibling container can run)
                conn = UnixHTTPConnection(docker_sock)
                conn.request("POST", "/images/create?fromImage=docker&tag=git")
                resp = conn.getresponse()
                resp.read()
                conn.close()
                if resp.status != 200:
                    raise Exception(f"Не удалось загрузить образ docker:git ({resp.status})")
                await callback.message.edit_text(
                    f"🐳 **Образ загружен.**\n"
                    "🚀 Запуск процесса обновления на хосте (git pull & rebuild)...",
                    parse_mode=ParseMode.MARKDOWN
                )

                # Create sibling container to run update
                create_body = {
                    "Image": "docker:git",
                    "Cmd": ["sh", "-c", (
                        'set -eu; '
                        'changes=$(git --no-optional-locks status --porcelain); '
                        '[ -z "$changes" ] || { echo "Есть локальные изменения. Обновление остановлено." >&2; exit 1; }; '
                        'git rev-parse --verify "@{upstream}" >/dev/null '
                        '|| { echo "Удалённая ветка не настроена." >&2; exit 1; }; '
                        'git pull --ff-only && docker compose up -d --build'
                    )],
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
                    "Файлы скачиваются и контейнер пересобирается на хосте.\n"
                    "При успешной сборке контейнер перезапустится.",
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
                    logger.error(f'Не удалось сохранить сведения о перезапуске: {rex}')
                # При отказе обновления текущий контейнер должен остаться доступным.
                return
            except Exception as docker_ex:
                logger.error(f'Ошибка обновления через Docker: {docker_ex}')
                text = f"❌ **Ошибка обновления через Docker-сокет**:\n`{str(docker_ex)[:200]}`"
                await callback.message.edit_text(text, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)
                return

        head_before = await git("rev-parse", "--verify", "HEAD")
        if head_before.returncode:
            raise RuntimeError("Не удалось определить текущую версию бота.")
        result = await git("pull", "--ff-only", timeout=45)
        if result.returncode:
            logger.warning("Git не смог обновить бота, код %s", result.returncode)
            text = "❌ **Обновление не выполнено.** Проверьте подключение и состояние удалённой ветки."
            await callback.message.edit_text(text, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)
            return
        head_after = await git("rev-parse", "--verify", "HEAD")
        if head_after.returncode:
            raise RuntimeError("Не удалось определить версию бота после обновления.")
        if head_after.stdout.strip() == head_before.stdout.strip():
            text = "✅ **Уже актуальная версия**"
            await callback.message.edit_text(text, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)
            return
        await restart_bot(client, callback)
    except Exception as e:
        logger.error("Не удалось выполнить обновление бота (%s)", type(e).__name__)
        await callback.message.edit_text(
            "❌ **Не удалось выполнить обновление.** Проверьте Git и журнал бота.",
            reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN,
        )
    finally:
        _bot_update_lock.release()

async def restart_bot(client: Client, callback: CallbackQuery):
    """Safely stop scheduler/browsers/SQLite and exit so watchdog restarts the process."""
    await callback.message.edit_text("♻️ **Перезапуск бота...**", parse_mode=ParseMode.MARKDOWN)
    await callback.answer()
    project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    import json
    try:
        restart_info_path = os.path.join(project_root, "restart_info.json")
        with open(restart_info_path, "w") as rf:
            json.dump({
                "chat_id": callback.message.chat.id,
                "message_id": callback.message.id
            }, rf)
    except Exception as rex:
        logger.error(f'Не удалось сохранить сведения о перезапуске: {rex}')

    try:
        import main
        if getattr(main, "scheduler", None) and main.scheduler.running:
            main.scheduler.shutdown(wait=False)
    except Exception as e:
        logger.error(f'Ошибка остановки планировщика при перезапуске: {e}')

    try:
        VoteEngine.cleanup_registered_orphans(include_current_owner=True)
    except Exception:
        pass

    try:
        from db.models import close_db
        close_db()
    except Exception:
        pass

    if os.name == "nt":
        os._exit(5)
    else:
        restart_script = os.path.join(project_root, "restart.sh")
        if os.path.exists(restart_script):
            subprocess.run(["chmod", "+x", restart_script], capture_output=True, cwd=project_root)
            subprocess.Popen(
                ["bash", restart_script],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                cwd=project_root,
                start_new_session=True,
            )
            os._exit(0)
        os._exit(5)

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
            logger.warning(f'Не удалось заменить сообщение главного меню: {e}')
        await cmd_start(client, callback.message, edit=False, user_id=callback.from_user.id)
    else:
        await cmd_start(client, callback.message, edit=True, user_id=callback.from_user.id)
    await callback.answer()

# ─── TEXT MESSAGE HANDLER ───

async def handle_text_message(client: Client, message: Message):
    """Handle text — accounts, proxies, alerts, delete, assign proxy"""
    from bot.operations import handle_payment_amount
    if message.text and await handle_payment_amount(client, message):
        return
    if not message.text or message.text.startswith("/"):
        return
    text = message.text.strip()
    user_id = message.from_user.id

    # Check if user is waiting to upload payment receipt
    plan = get_setting(f"waiting_receipt_{user_id}", "")
    if plan:
        await process_receipt_upload(client, message, user_id, plan, text_content=text)
        return

    # Check if user is adding promo code
    user_promo_num = get_pending_state("waiting_user_add_promo", user_id)
    if user_promo_num:
        clear_pending_state("waiting_user_add_promo", user_id)
        try:
            num = int(user_promo_num)
            promo = text.upper().strip()
            import re
            if not re.match(r"^[A-Z0-9]{16}$", promo):
                raise ValueError("Промокод должен состоять ровно из 16 символов латиницы и цифр.")

            # Check if this promo is already saved
            current = get_setting(f"promo_code_{num}", "")
            if current == promo:
                await message.reply(
                    f"⚠️ **Этот промокод уже сохранен в базе для формы №{num}!**",
                    reply_markup=InlineKeyboardMarkup([[
                        InlineKeyboardButton("◀ Назад", callback_data="user_promocodes")
                    ]])
                )
                return

            from utils.discord_parser import save_promo_value

            # Get first character for testing
            from db.models import get_all_promo_nicks
            nicks = get_all_promo_nicks()
            if not nicks:

                # No characters to test, just save it
                save_promo_value("code", num, promo)
                await message.reply(
                    f"✅ **Промокод №{num} сохранен без проверки** (в базе нет персонажей для теста).\n"
                    f"Код: `{promo}`",
                    reply_markup=InlineKeyboardMarkup([[
                        InlineKeyboardButton("◀ Назад", callback_data="user_promocodes")
                    ]])
                )
                return
            test_nick = nicks[0]["nick"]
            link = get_setting(f"promo_link_{num}", "")
            if not link:
                raise ValueError(f"Для формы №{num} еще не задана ссылка администратором.")
            status_msg = await message.reply("⏳ **Проверяю работоспособность промокода (выполняю тестовую отправку)...**")
            from engine.promo_voter import PromoVoterEngine
            def _test_submit():
                engine = PromoVoterEngine()
                try:
                    return engine.submit_promo(test_nick, promo, link, num - 1)
                finally:
                    engine.close_driver()
                    from db.models import close_db
                    close_db()

            res = await asyncio.to_thread(_test_submit)
            if res["success"]:
                save_promo_value("code", num, promo)
                await status_msg.edit_text(
                    f"✅ **Промокод №{num} успешно проверен и сохранен!**\n\n"
                    f"Код: `{promo}`\n"
                    f"Тестовый персонаж: `{test_nick}` (успешно отправлено).",
                    reply_markup=InlineKeyboardMarkup([[
                        InlineKeyboardButton("◀ Назад", callback_data="user_promocodes")
                    ]])
                )
            else:
                err = res.get("error", "ошибка при отправке формы")
                await status_msg.edit_text(
                    f"❌ **Промокод не работает или форма недоступна!**\n\n"
                    f"Ошибка: `{err}`\n"
                    f"Промокод не был сохранен.",
                    reply_markup=InlineKeyboardMarkup([[
                        InlineKeyboardButton("◀ Назад", callback_data="user_add_promo_menu")
                    ]])
                )
        except Exception as e:
            await message.reply(
                f"❌ **Ошибка**: {e}",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🎁 Промокоды Rebirth", callback_data="user_promocodes")]])
            )
        return

    # Check if user is adding promo nick
    if get_pending_state("waiting_promo_add_nick", user_id) == "1":
        clear_pending_state("waiting_promo_add_nick", user_id)
        import re
        from db.models import get_db, add_promo_nick, get_user_promo_nicks

        # Split by comma, semicolon or newline
        input_nicks = [n.strip() for n in re.split(r'[,;\n]', text) if n.strip()]
        conn = get_db()
        cursor = conn.execute("SELECT nick, owner_tg_id FROM promo_nicks")
        existing_nicks_map = {row["nick"].lower(): row["owner_tg_id"] for row in cursor.fetchall()}
        user_limit = get_user_limit(user_id)
        current_nicks = get_user_promo_nicks(user_id)
        current_count = len(current_nicks)
        added = []
        skipped_duplicate = []
        errors = []
        for n in input_nicks:
            n_lower = n.lower()
            if n_lower in existing_nicks_map:
                owner = existing_nicks_map[n_lower]
                if owner == user_id:
                    skipped_duplicate.append(f"• `{n}` (уже у вас в списке)")
                else:
                    skipped_duplicate.append(f"• `{n}` (уже есть у другого пользователя; автозаполнение сработает, отчет придет владельцу)")
            else:
                if current_count >= user_limit:
                    errors.append(f"• `{n}` (лимит {user_limit} перс.)")
                else:
                    try:
                        add_promo_nick(n, user_id)
                        added.append(f"• `{n}`")
                        current_count += 1
                    except Exception as ex:
                        errors.append(f"• `{n}` (ошибка: {ex})")
        msg_parts = []
        if added:
            msg_parts.append("✅ **Успешно добавлены:**\n" + "\n".join(added))
        if skipped_duplicate:
            msg_parts.append("ℹ️ **Пропущены (уже зарегистрированы):**\n" + "\n".join(skipped_duplicate))
        if errors:
            msg_parts.append("❌ **Не добавлены (ошибки/лимиты):**\n" + "\n".join(errors))
        reply_text = "\n\n".join(msg_parts) if msg_parts else "Ни одного никнейма не было введено."
        await message.reply(
            reply_text,
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🎁 Меню промокодов", callback_data="user_promocodes")]]),
            parse_mode=ParseMode.MARKDOWN
        )
        return

    if get_pending_state("waiting_admin_set_promo_time", user_id) == "1" and await is_admin_user(user_id):
        clear_pending_state("waiting_admin_set_promo_time", user_id)
        await message.reply("Полный набор запускается сразу. Неполный набор запускается с 15:00 МСК.")
        return

    # Check if admin is adding promo
    admin_promo_num = get_pending_state("waiting_admin_add_promo", user_id)
    if admin_promo_num and await is_admin_user(user_id):
        clear_pending_state("waiting_admin_add_promo", user_id)
        try:
            num = int(admin_promo_num)
            promo = text.upper().strip()
            import re
            if not re.match(r"^[A-Z0-9]{16}$", promo):
                raise ValueError("Промокод должен состоять ровно из 16 символов латиницы и цифр.")
            from utils.discord_parser import save_promo_value
            save_promo_value("code", num, promo)
            await message.reply(
                f"✅ **Промокод №{num} сохранен: `{promo}`**\n\n"
                f"Для запуска авто-заполнения перейдите в меню промокодов и нажмите «🚀 Запустить активацию».",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⚙️ Админка Промокодов", callback_data="admin_promocodes")]])
            )
        except Exception as e:
            await message.reply(
                f"❌ **Ошибка**: {e}",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⚙️ Админка Промокодов", callback_data="admin_promocodes")]])
            )
        return

    # Check if admin is setting promo link
    admin_link_num = get_pending_state("waiting_admin_set_promo_link", user_id)
    logger.debug(f"Admin promo link check: user_id={user_id}, admin_link_num='{admin_link_num}', is_admin={await is_admin_user(user_id)}")
    if admin_link_num and await is_admin_user(user_id):
        clear_pending_state("waiting_admin_set_promo_link", user_id)
        try:
            num = int(admin_link_num)
            link = text.strip()
            logger.info(f'Saving promo_link_{num} = {link}')
            if not (link.startswith("http://") or link.startswith("https://")):
                raise ValueError("Ссылка должна начинаться с http:// или https://")
            from utils.discord_parser import save_promo_value
            save_promo_value("link", num, link)
            logger.info(f'Successfully saved promo_link_{num}')
            await message.reply(
                f"✅ **Ссылка для промокода №{num} успешно обновлена!**",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⚙️ Админка Промокодов", callback_data="admin_promocodes")]])
            )
        except Exception as e:
            logger.error(f'Ошибка saving promo link: {e}')
            await message.reply(
                f"❌ **Ошибка**: {e}",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⚙️ Админка Промокодов", callback_data="admin_promocodes")]])
            )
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
                    parsed = parse_account_line(line)
                    if not parsed['error']:
                        email, password, nickname = parsed['email'], parsed['password'], parsed['nickname']
                        if not nickname:
                            errors.append(f"{email}: Не указан игровой никнейм персонажа")
                            continue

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
                        errors.append('Неверный формат строки. Используйте почта:пароль:игровой ник')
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
                logger.error(f'Ошибка изменения расписания: {e}')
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
            and not any(parts[0].lower().startswith(p) for p in ["http", "https"])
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
                user_accounts = get_user_accounts(user_id)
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
            parts = text.strip().split(":", 3)  # up to 4 parts: num:field:pass[:nick]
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
                    if assign_proxy_to_account(acc["id"], proxy_str):
                        await message.reply(
                            f"🔗 **Прокси назначен**\n"
                            f"Аккаунт: `{acc['email']}`\n"
                            f"Прокси: `{redact_proxy(proxy_str)[:50]}`",
                            reply_markup=keyboard,
                            parse_mode=ParseMode.MARKDOWN
                        )
                    else:
                        await message.reply(
                            "❌ **Неверный формат прокси.** Поддерживаются HTTP, HTTPS и SOCKS5.\n\n"
                            + get_proxy_formats_help(),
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

    # Detect: starts with HTTP/HTTPS/SOCKS5 protocol OR ip:port format (no @ sign)
    is_proxy_text = (
        any(single_line.lower().startswith(p) for p in ["http://", "https://", "socks5://", "socks5h://"])
        or (":" in single_line and "@" not in single_line
            and single_line.count(":") == 1 and " " not in single_line
            and parse_proxy(single_line) is not None)

        # GoLogin single line check (HTTP/HTTPS/SOCKS5)
        or (parse_proxy(single_line) is not None and any(p in single_line.lower() for p in ["http", "https", "socks5"]))

        # Multi-line: all lines look like proxies
        or (len(lines) > 1 and all(
            ":" in l and "@" not in l and not l.startswith("/")
            for l in lines if l.strip()
        ))
    )
    if is_proxy_text:
        if not await is_admin_user(user_id):
            await message.reply(
                "ℹ️ Чтобы привязать личный HTTP/HTTPS/SOCKS5 прокси к своему аккаунту, "
                "откройте **👤 Личный кабинет → ⚙️ Личный прокси**.",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("👤 Личный кабинет", callback_data="user_cabinet")
                ]]),
                parse_mode=ParseMode.MARKDOWN
            )
            return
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
    adding_account = get_pending_state('waiting_add_account', user_id) == '1'
    if adding_account or (":" in text and "@" in text.split(":", 1)[0]):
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
            if trial_until and trial_until.replace(' ', 'T') >= now_str:
                is_active = True
            elif sub_until and sub_until.replace(' ', 'T') >= now_str:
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
                parsed = parse_account_line(line)
                if parsed["error"]:
                    errors.append(f"{parsed.get('email', line[:40])}: {parsed['error']}")
                    continue
                email = parsed["email"]
                password = parsed["password"]
                nickname = parsed["nickname"]
                if not nickname:
                    errors.append(f"{email}: Не указан игровой никнейм персонажа")
                    continue

                # Check plan slots limit for non-admins
                if not is_adm:
                    limit = get_user_limit(user_id)
                    current_count = get_user_accounts_count(user_id)
                    if current_count >= limit:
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
                errors.append('Строка похожа на прокси. Для аккаунта используйте почта:пароль:игровой ник')
            else:
                errors.append('Неправильный формат. Используйте почта:пароль:игровой ник')
        if added:
            clear_pending_state('waiting_add_account', user_id)
        logger.info('Добавление аккаунтов: пользователь №%s, добавлено %s, ошибок %s', user_id, added, len(errors))
        msg = f"✅ Добавлено аккаунтов: `{added}`\n"
        if errors:
            msg += f"❌ Ошибок: `{len(errors)}`\n" + "\n".join(f"`{e[:100]}`" for e in errors[:5])
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("👤 В личный кабинет", callback_data="user_cabinet")],
            [InlineKeyboardButton("🏠 Главное меню", callback_data="back_main")]
        ])
        await message.reply(msg, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)
        return

async def process_screenshot_for_ocr(client: Client, message: Message, user_id: int):
    """Downloads a photo or document screenshot, calls Gemini Vision API, and suggests actions"""
    clear_pending_state("waiting_admin_upload_screenshot", user_id)
    status_msg = await message.reply("⏳ **Загрузка и анализ скриншота через Gemini Vision API...**")
    file_path = await message.download()
    if not file_path:
        await status_msg.edit_text("❌ **Ошибка загрузки файла.**")
        return
    try:
        from utils.gemini_ocr import extract_promo_from_image
        promo = await asyncio.to_thread(extract_promo_from_image, file_path)
        if promo:
            keyboard = InlineKeyboardMarkup([
                [
                    InlineKeyboardButton("🔑 Запустить как №1", callback_data=f"promo_confirm_ocr_1_{promo}"),
                    InlineKeyboardButton("🔑 Запустить как №2", callback_data=f"promo_confirm_ocr_2_{promo}")
                ],
                [
                    InlineKeyboardButton("🔑 Запустить как №3", callback_data=f"promo_confirm_ocr_3_{promo}"),
                    InlineKeyboardButton("🔑 Запустить как №4", callback_data=f"promo_confirm_ocr_4_{promo}")
                ],
                [
                    InlineKeyboardButton("🔑 Запустить как №5", callback_data=f"promo_confirm_ocr_5_{promo}")
                ],
                [
                    InlineKeyboardButton("🔄 Попробовать другой", callback_data="promo_scan_prompt"),
                    InlineKeyboardButton("◀ Отмена", callback_data="admin_promocodes")
                ]
            ])
            await status_msg.edit_text(
                f"🤖 **Gemini распознал промокод:** `{promo}`\n\n"
                f"Подтвердите и выберите Яндекс Форму для автоматического ввода:",
                reply_markup=keyboard
            )
        else:
            await status_msg.edit_text(
                "❌ **Не удалось распознать промокод на скриншоте.**\n"
                "Убедитесь, что скриншот содержит 16-значный буквенно-цифровой код.",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("🔄 Повторить попытку", callback_data="promo_scan_prompt"),
                    InlineKeyboardButton("◀ Назад", callback_data="admin_promocodes")
                ]])
            )
    except Exception as e:
        await status_msg.edit_text(
            f"❌ **Ошибка распознавания**: `{e}`",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("🔄 Повторить попытку", callback_data="promo_scan_prompt"),
                InlineKeyboardButton("◀ Назад", callback_data="admin_promocodes")
            ]])
        )
    finally:
        try:
            os.remove(file_path)
        except:
            pass

# ─── DOCUMENT HANDLER ───

async def handle_document(client: Client, message: Message):
    """Handle uploaded files (proxies.txt)"""
    if not message.document:
        return
    user_id = message.from_user.id

    # Check if admin is uploading screenshot as document for promo OCR
    if get_pending_state("waiting_admin_upload_screenshot", user_id) == "1" and await is_admin_user(user_id):
        await process_screenshot_for_ocr(client, message, user_id)
        return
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
    """Handle uploaded screenshots/photos (payment receipts / Gemini OCR)"""
    user_id = message.from_user.id

    # Check if admin is uploading screenshot for promo OCR
    if get_pending_state("waiting_admin_upload_screenshot", user_id) == "1" and await is_admin_user(user_id):
        await process_screenshot_for_ocr(client, message, user_id)
        return
    plan = get_setting(f"waiting_receipt_{user_id}", "")
    if plan:
        photo_file_id = message.photo.file_id if hasattr(message.photo, "file_id") else message.photo[-1].file_id
        text_content = message.caption
        await process_receipt_upload(client, message, user_id, plan, text_content=text_content, photo_file_id=photo_file_id)
        return

def sync_check_admin_vote(acc: dict) -> dict:
    """Администратор использует ту же точную проверку, что и пользователь."""
    return _sync_check_vote_history(acc, include_history=True)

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
    await _publish_manual_check(client, acc, res, force=True)
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("◀ Назад к списку", callback_data="admin_check_vote_list")
    ]])
    text = _build_admin_vote_check_text(acc, res)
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
    """Последовательно проверить историю голосов всех запущенных сегодня аккаунтов."""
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
    from db.models import get_db, get_now
    conn = get_db()
    started_day = get_now().date()
    today_str = started_day.isoformat()
    counters = {"confirmed": 0, "waiting": 0, "technical": 0, "account": 0, "not_run": 0}

    for idx, acc in enumerate(accounts):
        vote = conn.execute(
            "SELECT * FROM votes WHERE account_id=? AND date(voted_at)=? ORDER BY id DESC LIMIT 1",
            (acc["id"], today_str)
        ).fetchone()

        previous = _previous_vote_waits(conn, acc['id'], today_str)
        if vote and not previous:
            if vote["confirmed"]:
                status_lines[idx] = f"👤 {acc['nickname'] or acc['email']}: ✅ Голос найден (ранее)"
                counters["confirmed"] += 1
                continue
            elif vote["already_voted"]:
                status_lines[idx] = f"👤 {acc['nickname'] or acc['email']}: ✅ Уже голосовал (ранее)"
                counters["confirmed"] += 1
                continue
        elif not vote and not previous:
            status_lines[idx] = f"👤 {acc['nickname'] or acc['email']}: ⚪ Не запускался"
            counters["not_run"] += 1
            continue

        status_lines[idx] = f"👤 {acc['nickname'] or acc['email']}: 🔄 Проверяем..."
        status_text = "🔍 **Массовая проверка голосов...**\n\n" + "\n".join(status_lines)
        try:
            await msg.edit_text(status_text, parse_mode=ParseMode.MARKDOWN)
        except Exception:
            pass
        res = await asyncio.to_thread(sync_check_admin_vote, acc)
        await _publish_manual_check(client, acc, res)
        if res["success"]:
            status_lines[idx] = f"👤 {acc['nickname'] or acc['email']}: ✅ Голос найден"
            counters["confirmed"] += 1
        elif res.get("status") == "not_found":
            status_lines[idx] = f"👤 {acc['nickname'] or acc['email']}: ⏳ Пока не найден в истории"
            counters["waiting"] += 1
        elif res.get("technical_error"):
            status_lines[idx] = (
                f"👤 {acc['nickname'] or acc['email']}: ⚠️ Техническая ошибка "
                f"({res['error'][:60]})"
            )
            counters["technical"] += 1
        else:
            status_lines[idx] = f"👤 {acc['nickname'] or acc['email']}: ❌ Ошибка аккаунта ({res['error'][:60]})"
            counters["account"] += 1
        status_text = "🔍 **Массовая проверка голосов...**\n\n" + "\n".join(status_lines)
        try:
            await msg.edit_text(status_text, parse_mode=ParseMode.MARKDOWN)
        except Exception:
            pass

    from bot.vote_reports import publish_vote_updates
    await publish_vote_updates(client, accounts, force=True)
    summary = (
        "\n\n**Итого:** "
        f"✅ {counters['confirmed']} | ⏳ {counters['waiting']} | "
        f"⚠️ {counters['technical']} | ❌ {counters['account']} | ⚪ {counters['not_run']}"
    )
    status_text = "🔍 **Массовая проверка голосов завершена!**\n\n" + "\n".join(status_lines) + summary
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

# ─── PROMOCODES HANDLERS ───

async def user_promocodes(client: Client, callback: CallbackQuery):
    user_id = callback.from_user.id
    from db.models import get_user_promo_nicks, get_promo_history_for_user
    nicks = get_user_promo_nicks(user_id)
    history = get_promo_history_for_user(user_id)

    # Map history to dict: nick -> tab_index -> status
    status_map = {}
    for h in history:
        nick = h["nick"]
        tab = h["tab_index"]
        status = h["status"]
        if nick not in status_map:
            status_map[nick] = {}

        # Keep latest status
        if tab not in status_map[nick]:
            status_map[nick][tab] = status

    # Load current codes
    promos_list = []
    for i in range(5):
        p = get_setting(f"promo_code_{i+1}", "")
        status = f"`{p}`" if p else "❌ Не задан"
        promos_list.append(f"• Промокод №{i+1}: {status}")
    promos_text = "\n".join(promos_list)
    text = "🎁 **Промокоды Rebirth**\n\n"
    text += "Здесь вы можете привязать персонажей, для которых бот будет автоматически заполнять Яндекс Формы с промокодами по субботам.\n\n"
    text += f"📋 **Текущие промокоды в базе за сегодня:**\n{promos_text}\n\n"
    if not nicks:
        text += "❌ **У вас пока нет привязанных персонажей.**\nДобавьте хотя бы одного персонажа с помощью кнопки ниже."
    else:
        text += "👤 **Ваши персонажи и статус ввода за сегодня:**\n"
        for n in nicks:
            nick = n["nick"]
            emoji_list = []
            for i in range(5):
                st = status_map.get(nick, {}).get(i)
                if st == "success":
                    emoji_list.append("✅")
                elif st == "failed":
                    emoji_list.append("❌")
                elif st == "uncertain":
                    emoji_list.append("⚠️")
                else:
                    emoji_list.append("⏳")
            status_line = " ".join(f"{i+1}:{emoji_list[i]}" for i in range(5))
            text += f"• `{nick}` — {status_line}\n"
    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("➕ Добавить промокод", callback_data="user_add_promo_menu")
        ],
        [
            InlineKeyboardButton("➕ Добавить персонажа", callback_data="promo_add_nick"),
            InlineKeyboardButton("❌ Удалить персонажа", callback_data="promo_del_nick_menu")
        ],
        [
            InlineKeyboardButton("◀ Назад в главное меню", callback_data="back_main")
        ]
    ])
    await callback.message.edit_text(text, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)
    await callback.answer()

async def promo_add_nick_prompt(client: Client, callback: CallbackQuery):
    user_id = callback.from_user.id
    set_pending_state("waiting_promo_add_nick", user_id, "1")
    await callback.message.edit_text(
        "📝 **Добавление персонажа для промокодов**\n\n"
        "Напишите имя персонажа (никнейм) ровно так, как он пишется в игре:",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("◀ Отмена", callback_data="user_promocodes")
        ]])
    )
    await callback.answer()

async def promo_del_nick_menu(client: Client, callback: CallbackQuery):
    user_id = callback.from_user.id
    from db.models import get_user_promo_nicks
    nicks = get_user_promo_nicks(user_id)
    if not nicks:
        await callback.answer("У вас нет добавленных персонажей", show_alert=True)
        return
    buttons = []
    for n in nicks:
        buttons.append([InlineKeyboardButton(f"❌ Удалить {n['nick']}", callback_data=f"promo_del_{n['id']}")])
    buttons.append([InlineKeyboardButton("◀ Назад", callback_data="user_promocodes")])
    await callback.message.edit_text(
        "🗑 **Удаление персонажа**\n\nВыберите персонажа, которого хотите удалить:",
        reply_markup=InlineKeyboardMarkup(buttons)
    )
    await callback.answer()

async def promo_del_nick(client: Client, callback: CallbackQuery):
    user_id = callback.from_user.id
    nick_id = int(callback.data.split("_")[-1])
    from db.models import delete_promo_nick
    success = delete_promo_nick(nick_id, user_id)
    if success:
        await callback.answer("Персонаж удален", show_alert=True)
    else:
        await callback.answer("Ошибка при удалении", show_alert=True)
    await user_promocodes(client, callback)

async def user_add_promo_menu(client: Client, callback: CallbackQuery):
    buttons = []
    buttons.append([
        InlineKeyboardButton("🔑 Промик №1", callback_data="user_add_promo_1"),
        InlineKeyboardButton("🔑 Промик №2", callback_data="user_add_promo_2")
    ])
    buttons.append([
        InlineKeyboardButton("🔑 Промик №3", callback_data="user_add_promo_3"),
        InlineKeyboardButton("🔑 Промик №4", callback_data="user_add_promo_4")
    ])
    buttons.append([
        InlineKeyboardButton("🔑 Промик №5", callback_data="user_add_promo_5")
    ])
    buttons.append([
        InlineKeyboardButton("◀ Назад", callback_data="user_promocodes")
    ])
    await callback.message.edit_text(
        "📝 **Выбор номера промокода для добавления**\n\n"
        "Выберите, для какой формы вы хотите ввести промокод. "
        "Бот проверит его работоспособность перед сохранением.",
        reply_markup=InlineKeyboardMarkup(buttons)
    )
    await callback.answer()

async def user_add_promo_prompt(client: Client, callback: CallbackQuery):
    user_id = callback.from_user.id
    num = int(callback.data.split("_")[-1])
    set_pending_state("waiting_user_add_promo", user_id, str(num))
    current = get_setting(f"promo_code_{num}", "не задан")
    await callback.message.edit_text(
        f"🔑 **Ввод промокода для Формы №{num}**\n\n"
        f"Текущий промокод: `{current}`\n\n"
        "Отправьте 16-значный буквенно-цифровой промокод в ответном сообщении.\n"
        "⚠️ **Важно:** Бот выполнит тестовый вход и отправку формы для одного случайного персонажа, чтобы проверить работоспособность кода.",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("◀ Отмена", callback_data="user_add_promo_menu")
        ]])
    )
    await callback.answer()

async def admin_promocodes(client: Client, callback: CallbackQuery):
    user_id = callback.from_user.id
    from db.models import get_all_promo_nicks
    global promo_activation_in_progress
    nicks_count = len(get_all_promo_nicks())

    # Links & Codes
    details_text = ""
    for i in range(5):
        link = get_setting(f"promo_link_{i+1}", "не задана")
        code = get_setting(f"promo_code_{i+1}", "не задан")
        details_text += f"**Форма №{i+1}:**\n🔗 Ссылка: `{link}`\n🔑 Промокод: `{code}`\n\n"
    status_msg = "⚠️ **Внимание:** В данный момент запущен процесс авто-ввода промокодов в фоне!\n\n" if promo_activation_in_progress else ""
    text = (
        "⚙️ **Админка Промокодов Rebirth**\n\n"
        f"{status_msg}"
        f"👥 Всего персонажей в базе: `{nicks_count}`\n\n"
        f"📋 **Текущие настройки промокодов:**\n{details_text}"
    )
    activation_btn = (
        InlineKeyboardButton("🛑 Остановить ввод", callback_data="promo_stop_activation")
        if promo_activation_in_progress
        else InlineKeyboardButton("🚀 Запустить активацию", callback_data="promo_run_activation")
    )
    keyboard = InlineKeyboardMarkup([
        [
            activation_btn
        ],
        [
            InlineKeyboardButton("🚀 **СУПЕР-ПУК** (3 браузера)", callback_data="promo_super_puck"),
            InlineKeyboardButton("🔄 Обновить список", callback_data="promo_clear_today")
        ],
        [
            InlineKeyboardButton("🔑 Промик №1", callback_data="promo_run_prompt_1"),
            InlineKeyboardButton("🔗 Ссылка №1", callback_data="promo_set_link_1"),
            InlineKeyboardButton("🗑 Удалить №1", callback_data="promo_del_code_1"),
        ],
        [
            InlineKeyboardButton("🔑 Промик №2", callback_data="promo_run_prompt_2"),
            InlineKeyboardButton("🔗 Ссылка №2", callback_data="promo_set_link_2"),
            InlineKeyboardButton("🗑 Удалить №2", callback_data="promo_del_code_2"),
        ],
        [
            InlineKeyboardButton("🔑 Промик №3", callback_data="promo_run_prompt_3"),
            InlineKeyboardButton("🔗 Ссылка №3", callback_data="promo_set_link_3"),
            InlineKeyboardButton("🗑 Удалить №3", callback_data="promo_del_code_3"),
        ],
        [
            InlineKeyboardButton("🔑 Промик №4", callback_data="promo_run_prompt_4"),
            InlineKeyboardButton("🔗 Ссылка №4", callback_data="promo_set_link_4"),
            InlineKeyboardButton("🗑 Удалить №4", callback_data="promo_del_code_4"),
        ],
        [
            InlineKeyboardButton("🔑 Промик №5", callback_data="promo_run_prompt_5"),
            InlineKeyboardButton("🔗 Ссылка №5", callback_data="promo_set_link_5"),
            InlineKeyboardButton("🗑 Удалить №5", callback_data="promo_del_code_5"),
        ],
        [
            InlineKeyboardButton("🔄 Тестовый парсинг из Discord", callback_data="promo_test_discord"),
            InlineKeyboardButton("📢 Опубликовать в гильдию", callback_data="promo_sync_guild_post")
        ],
        [
            InlineKeyboardButton("⚙️ Автопарсинг и автозапуск", callback_data="promo_schedule_menu")
        ],
        [
            InlineKeyboardButton("🤖 Сканировать скриншот", callback_data="promo_scan_prompt"),
            InlineKeyboardButton("◀ Назад", callback_data="back_main")
        ]
    ])
    await callback.message.edit_text(text, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN, disable_web_page_preview=True)
    await callback.answer()

async def admin_add_promo_prompt(client: Client, callback: CallbackQuery):
    user_id = callback.from_user.id
    num = int(callback.data.split("_")[-1])
    set_pending_state("waiting_admin_add_promo", user_id, str(num))
    await callback.message.edit_text(
        f"🔑 **Ввод промокода для Формы №{num}**\n\n"
        "Введите 16-значный буквенно-цифровой промокод. Бот автоматически заполнит его для всех персонажей в фоне.",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("◀ Отмена", callback_data="admin_promocodes")
        ]])
    )
    await callback.answer()

async def promo_scan_prompt(client: Client, callback: CallbackQuery):
    user_id = callback.from_user.id
    set_pending_state("waiting_admin_upload_screenshot", user_id, "1")
    await callback.message.edit_text(
        "🤖 **Распознавание промокода через Gemini**\n\n"
        "Отправьте скриншот с промокодом (картинкой) в этот чат. Бот проанализирует изображение и предложит распознанный код для подтверждения.",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("◀ Отмена", callback_data="admin_promocodes")
        ]])
    )
    await callback.answer()

async def promo_set_link_prompt(client: Client, callback: CallbackQuery):
    user_id = callback.from_user.id
    num = int(callback.data.split("_")[-1])
    set_pending_state("waiting_admin_set_promo_link", user_id, str(num))
    current = get_setting(f"promo_link_{num}", "не задана")
    await callback.message.edit_text(
        f"📝 **Изменение ссылки для промокода №{num}**\n\n"
        f"Текущая ссылка:\n`{current}`\n\n"
        "Отправьте новую ссылку на Яндекс Форму в ответном сообщении:",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("◀ Отмена", callback_data="admin_promocodes")
        ]])
    )
    await callback.answer()

async def promo_confirm_ocr_run(client: Client, callback: CallbackQuery):
    parts = callback.data.split("_")
    num = int(parts[3])
    promo = parts[4]
    user_id = callback.from_user.id
    from utils.discord_parser import save_promo_value
    save_promo_value("code", num, promo)
    await callback.message.edit_text(
        f"✅ **Промокод №{num} сохранен через OCR: `{promo}`**\n\n"
        f"Для запуска авто-заполнения перейдите в меню промокодов и нажмите «🚀 Запустить активацию».",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("⚙️ Админка Промокодов", callback_data="admin_promocodes")
        ]])
    )
    await callback.answer()

async def promo_del_code_cb(client: Client, callback: CallbackQuery):
    num = int(callback.data.split("_")[-1])
    from utils.discord_parser import save_promo_value
    save_promo_value("code", num, "")
    await callback.answer(f"Промокод №{num} удален из базы", show_alert=True)
    await admin_promocodes(client, callback)

async def promo_test_discord_cb(client: Client, callback: CallbackQuery):
    user_id = callback.from_user.id
    await callback.answer("Запускаю ручной парсинг Discord...", show_alert=False)
    token = os.getenv("DISCORD_USER_TOKEN", "").strip()
    channel_id = os.getenv("DISCORD_CHANNEL_ID", "").strip()
    if not token or not channel_id:
        await callback.message.edit_text(
            "❌ **Discord-токен или ID канала не заданы в .env файле!**",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("◀ Назад", callback_data="admin_promocodes")]])
        )
        return

    # Сброс старых кодов, если наступила новая суббота
    from utils.discord_parser import reset_promos_on_new_saturday_if_needed, filter_today_messages
    reset_promos_on_new_saturday_if_needed()
    await callback.message.edit_text("⏳ **Считываю сообщения и проверяю заголовки форм...**")
    from utils.discord_parser import collect_discord_promo_messages, fetch_discord_messages, get_ready_promo_forms
    messages = await asyncio.to_thread(fetch_discord_messages, token, channel_id)
    if not messages:
        await callback.message.edit_text(
            "❌ **Не удалось получить сообщения из Discord.** Проверьте правильность токена и ID канала.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("◀ Назад", callback_data="admin_promocodes")]])
        )
        return

    # Фильтруем сообщения по сегодняшнему дню
    messages = filter_today_messages(messages)
    if not messages:
        await callback.message.edit_text(
            "ℹ️ **Сегодня новых промокодов в Discord пока не опубликовано.**",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("◀ Назад", callback_data="admin_promocodes")]]),
            parse_mode=ParseMode.MARKDOWN
        )
        return
    updated_codes = await collect_discord_promo_messages(messages)
    ready = get_ready_promo_forms()
    form_list = ", ".join(f"№{index + 1}" for index, _, _ in ready) or "пока нет"
    res_text = (
        f"🔄 **Итоги сбора из Discord**\n\n"
        f"Готовые пары: {form_list}\n"
        f"Обновлено промокодов: {len(updated_codes)}"
    )
    await callback.message.edit_text(
        res_text,
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("◀ Назад", callback_data="admin_promocodes")]]),
        parse_mode=ParseMode.MARKDOWN
    )

async def promo_sync_guild_post_cb(client: Client, callback: CallbackQuery):
    import config
    from pyrogram.enums import ParseMode
    from utils.discord_parser import sync_promos_to_guild
    if not config.GUILD_CHAT_ID:
        await callback.message.edit_text(
            "❌ **GUILD_CHAT_ID не настроен в .env!**\n\n"
            "Пожалуйста, добавьте в файл `.env` параметр `GUILD_CHAT_ID` (например, `-1001234567890`), "
            "чтобы бот знал, куда отправлять промокоды.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("◀ Назад", callback_data="admin_promocodes")]])
        )
        await callback.answer()
        return
    await callback.answer("Запускаю синхронизацию с группой гильдии...", show_alert=False)
    try:
        posted = await sync_promos_to_guild(client)
        res_text = (
            "✅ **Синхронизация с гильдией завершена!**\n\n"
            f"Опубликовано новых промокодов: `{posted}`\n"
            f"ID чата: `{config.GUILD_CHAT_ID}`\n"
            f"ID топика: `{config.GUILD_THREAD_ID or 'не используется'}`\n\n"
            "Проверьте тему в вашей группе Telegram."
        )
    except Exception as e:
        res_text = (
            "❌ **Ошибка при отправке сообщений в группу!**\n\n"
            f"Ошибка: `{e}`\n\n"
            "Убедитесь, что:\n"
            "1. Бот добавлен в группу в качестве администратора.\n"
            "2. У бота есть права на отправку сообщений и управление темами (если используются топики).\n"
            "3. Указан верный `GUILD_CHAT_ID` и `GUILD_THREAD_ID`."
        )
    await callback.message.edit_text(
        res_text,
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("◀ Назад", callback_data="admin_promocodes")]]),
        parse_mode=ParseMode.MARKDOWN
    )

async def promo_schedule_menu_cb(client: Client, callback: CallbackQuery):
    auto_enabled = get_setting("promo_auto_enabled", "True").lower() == "true"
    status = "✅ Включён" if auto_enabled else "❌ Выключен"
    text = (
        "⚙️ **Автозапуск промокодов Rebirth**\n\n"
        f"{status}\n\n"
        "По субботам бот проверяет Discord каждые 5 минут. "
        "Если собраны все 5 пар «код и ссылка», он запускает их вместе. "
        "В 15:00 МСК запускает готовые формы, если комплект ещё неполный. "
        "После 15:00 добавляет в работу оставшиеся формы по мере появления."
    )
    toggle_text = "❌ Отключить автозапуск" if auto_enabled else "✅ Включить автозапуск"
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton(toggle_text, callback_data="promo_schedule_toggle")],
        [InlineKeyboardButton("◀ Назад", callback_data="admin_promocodes")],
    ])
    await callback.message.edit_text(text, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)
    await callback.answer()

async def promo_schedule_toggle_cb(client: Client, callback: CallbackQuery):
    current = get_setting("promo_auto_enabled", "True").lower() == "true"
    new_val = "False" if current else "True"
    set_setting("promo_auto_enabled", new_val)
    status_msg = "автозапуск по субботам отключен" if new_val == "False" else "автозапуск по субботам включен"
    await callback.answer(f"Изменено: {status_msg}", show_alert=True)
    await promo_schedule_menu_cb(client, callback)

async def promo_schedule_set_time_cb(client: Client, callback: CallbackQuery):
    await promo_schedule_menu_cb(client, callback)

async def promo_clear_today_cb(client: Client, callback: CallbackQuery):
    """Обновление интерфейса сохраняет историю, защищающую уже отправленные формы."""
    promo_cache.load(force=True)
    add_audit_log(callback.from_user.id, 'promo_view_refreshed', 'История отправок сохранена')
    await callback.answer("Список обновлён. Отправленные формы сохранены.", show_alert=True)
    await admin_promocodes(client, callback)

async def promo_run_activation_cb(client: Client, callback: CallbackQuery):
    user_id = callback.from_user.id
    global promo_activation_in_progress
    if promo_activation_in_progress or _promo_lock.locked():
        await callback.answer("❌ Авто-ввод уже запущен!", show_alert=True)
        return

    has_promos = False
    for i in range(5):
        if get_setting(f"promo_code_{i+1}", "").strip():
            has_promos = True
            break
    if not has_promos:
        await callback.answer("❌ Нет ни одного заданного промокода для активации", show_alert=True)
        return
    status_msg = await callback.message.edit_text(
        "🚀 **Запущена автоматическая активация промокодов Rebirth**\n\n"
        "Бот по очереди проверит все заданные промокоды и заполнит Яндекс Формы для персонажей в фоне.\n"
        "По завершении вы получите отчет в этом чате.",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("🛑 Остановить ввод", callback_data="promo_stop_activation")],
            [InlineKeyboardButton("⚙️ Админка Промокодов", callback_data="admin_promocodes")]
        ])
    )
    await callback.answer()

    # Launch background task
    asyncio.create_task(run_promo_activation_task(client, user_id, status_msg.id))

async def promo_run_super_puck_cb(client: Client, callback: CallbackQuery):
    user_id = callback.from_user.id
    global promo_activation_in_progress
    if promo_activation_in_progress or _promo_lock.locked():
        await callback.answer("❌ Авто-ввод уже запущен!", show_alert=True)
        return

    has_promos = False
    for i in range(5):
        if get_setting(f"promo_code_{i+1}", "").strip():
            has_promos = True
            break
    if not has_promos:
        await callback.answer("❌ Нет ни одного заданного промокода для активации", show_alert=True)
        return
    workers = min(3, config.MAX_CONCURRENT_VOTES)
    status_msg = await callback.message.edit_text(
        f"🚀 **СУПЕР-ПУК АКТИВИРОВАН!** ({workers} браузера параллельно)\n\n"
        f"Запускаю {workers} экземпляра браузера для одновременного ввода промокодов.\n"
        "По завершении вы получите отчет в этом чате.",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("🛑 Остановить ввод", callback_data="promo_stop_activation")],
            [InlineKeyboardButton("⚙️ Админка Промокодов", callback_data="admin_promocodes")]
        ])
    )
    await callback.answer("🚀 Супер-пук запущен!", show_alert=True)

    # Launch background task with super_puck=True
    asyncio.create_task(run_promo_activation_task(client, user_id, status_msg.id, super_puck=True))

async def promo_stop_activation_cb(client: Client, callback: CallbackQuery):
    global promo_activation_in_progress, promo_cancel_requested
    if not promo_activation_in_progress and not _promo_lock.locked():
        await callback.answer("Ввод промокодов не активен", show_alert=True)
        return
    promo_cancel_requested = True
    await callback.message.edit_text(
        "🛑 **Отправлен запрос на остановку авто-ввода.**\n"
        "Бот завершит текущую операцию и остановит процесс.",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("⚙️ Админка Промокодов", callback_data="admin_promocodes")
        ]])
    )
    await callback.answer("Останавливаю...", show_alert=True)

async def run_promo_activation_task(
    client: Client, admin_tg_id: int, status_msg_id: int = None, super_puck: bool = False, *, forms=None,
):
    from db.models import get_all_promo_nicks
    from engine.promo_voter import create_engine
    global promo_activation_in_progress, promo_cancel_requested
    if promo_activation_in_progress or _promo_lock.locked():
        logger.warning('Активация промокодов уже выполняется; повторный запуск пропущен')
        try:
            await client.send_message(
                admin_tg_id,
                "⚠️ Авто-ввод промокодов уже запущен — повторный запуск отменён."
            )
        except Exception:
            pass
        return False

    async with _promo_lock:
        promo_activation_in_progress = True
        promo_cancel_requested = False
        try:
            promo_cache.load(force=True)
            nicks_data = get_all_promo_nicks()

            if forms is None:
                from utils.discord_parser import FORM_NUMBERS
                forms = []
                for number in FORM_NUMBERS:
                    code = get_setting(f"promo_code_{number}").strip()
                    link = get_setting(f"promo_link_{number}").strip()
                    if code and link:
                        forms.append((number - 1, code, link))
        except Exception as prepare_error:
            promo_activation_in_progress = False
            logger.error(f'Не удалось подготовить ввод промокодов: {prepare_error}')
            try:
                await client.send_message(
                    admin_tg_id,
                    f"❌ **Не удалось подготовить ввод промокодов:** {prepare_error}",
                )
            except Exception:
                pass
            return False

        if not nicks_data:
            promo_activation_in_progress = False
            await client.send_message(admin_tg_id, "❌ **Нет персонажей в базе данных для ввода промокодов.**")
            return False

        active_forms = forms
        if not active_forms:
            promo_activation_in_progress = False
            await client.send_message(admin_tg_id, "❌ **Нет ни одной пары промокод/ссылка для запуска.**")
            return False
        nicks = [n["nick"] for n in nicks_data]
        owners = {n["nick"]: n["owner_tg_id"] for n in nicks_data}
        total_ops = len(nicks) * len(active_forms)
        current_op = 0
        if not status_msg_id:
            try:
                status_msg = await client.send_message(
                    chat_id=admin_tg_id,
                    text="🚀 **Запуск авто-ввода промокодов Rebirth...**"
                )
                status_msg_id = status_msg.id
            except Exception:
                pass

        num_drivers = min(3, config.MAX_CONCURRENT_VOTES) if super_puck else 1
        engine = None
        try:
            engine = await asyncio.to_thread(create_engine, num_drivers)
        except Exception as create_ex:
            promo_activation_in_progress = False
            logger.error(f'Не удалось создать движок промокодов: {create_ex}')
            await client.send_message(
                admin_tg_id,
                f"❌ **Не удалось запустить браузер промокодов:** {create_ex}",
            )
            return False
        mode_text = f" 🚀 **СУПЕР-ПУК** ({num_drivers} браузера)" if (super_puck and num_drivers > 1) else ""
        success_count = 0
        failed_count = 0
        skipped_count = 0
        user_notifications = {}
        stopped_by_error = False
        stopped_error_msg = ""
        spinners = ["⏳", "⚙️", "🌀", "⚡"]
        start_time = time.time()
        last_status_update = 0
        STATUS_UPDATE_INTERVAL = 2.0

        if status_msg_id:
            try:
                await client.edit_message_text(
                    chat_id=admin_tg_id,
                    message_id=status_msg_id,
                    text=f"🔥 **Разогрев браузеров...**{mode_text}",
                    parse_mode=ParseMode.MARKDOWN
                )
            except Exception:
                pass
        logger.info(f'Подготовка {num_drivers} браузеров и {len(active_forms)} форм…')
        try:
            if hasattr(engine, "prewarm_all"):
                await asyncio.to_thread(engine.prewarm_all, active_forms)
            else:
                await asyncio.to_thread(engine.prewarm_forms, active_forms)
        except Exception as warm_ex:
            promo_activation_in_progress = False
            logger.error(f'Ошибка прогрева браузеров промокодов: {warm_ex}')
            try:
                close_method = engine.close_all if hasattr(engine, "close_all") else engine.close_driver
                await asyncio.to_thread(close_method)
            except Exception:
                pass
            await client.send_message(admin_tg_id, f"❌ **Ошибка прогрева форм:** {warm_ex}")
            return False
        logger.info('Подготовка завершена')

        async def process_one_result(nick, res, num_index, promo, link):
            nonlocal success_count, failed_count, skipped_count, stopped_by_error, stopped_error_msg, last_status_update, current_op
            global promo_cancel_requested
            owner_id = owners.get(nick)
            current_op += 1

            now = time.time()
            if status_msg_id and (now - last_status_update >= STATUS_UPDATE_INTERVAL or current_op == total_ops):
                try:
                    pct = int(current_op / total_ops * 100) if total_ops > 0 else 0
                    spin = spinners[current_op % len(spinners)]
                    bar = "█" * (pct // 10) + "░" * (10 - (pct // 10))
                    elapsed = int(now - start_time)
                    elapsed_str = f"{elapsed // 60:02d}:{elapsed % 60:02d}"
                    status_text = (
                        f"{spin} **Выполняется авто-ввод промокодов Rebirth...**{mode_text}\n\n"
                        f"⏱ **Прошло времени:** `{elapsed_str}`\n"
                        f"📊 **Прогресс:** `[{bar}] {pct}%` ({current_op}/{total_ops})\n"
                        f"👤 Персонаж: `{nick}`\n"
                        f"🔑 Форма: `№{num_index+1}` (Код: `{promo}`)\n\n"
                        f"├ ✅ Успешно: `{success_count}`\n"
                        f"├ ❌ Ошибок: `{failed_count}`\n"
                        f"└ 🔄 Пропущено: `{skipped_count}`"
                    )
                    try:
                        await asyncio.wait_for(
                            client.edit_message_text(
                                chat_id=admin_tg_id,
                                message_id=status_msg_id,
                                text=status_text,
                                reply_markup=InlineKeyboardMarkup([
                                    [InlineKeyboardButton("🛑 Остановить ввод", callback_data="promo_stop_activation")]
                                ]),
                                parse_mode=ParseMode.MARKDOWN
                            ),
                            timeout=5.0
                        )
                        last_status_update = now
                    except asyncio.TimeoutError:
                        logger.warning('Таймаут обновления состояния в Telegram')
                    except Exception as edit_ex:
                        logger.warning(f'Не удалось обновить состояние в Telegram: {edit_ex}')
                except Exception as status_ex:
                    logger.debug(f'Не удалось обновить ход выполнения: {status_ex}')
            actual_index = res.get("detected_index", num_index)
            if res.get("error") == "already_submitted" or promo_cache.is_sent(nick, actual_index):
                skipped_count += 1
                return not promo_cancel_requested
            if res["success"]:
                success_count += 1
                promo_cache.mark_sent(nick, actual_index)
                if owner_id:
                    user_notifications.setdefault(owner_id, []).append(
                        f"• `{nick}`: Промокод №{actual_index+1} (`{promo}`) — ✅ Успешно"
                    )
            else:
                failed_count += 1
                error_msg = res.get('error', 'ошибка ввода')
                if res.get("uncertain"):
                    promo_cache.mark_sent(nick, actual_index)
                    error_msg = f"{error_msg}. Повторная отправка отключена во избежание дубля"
                if owner_id:
                    user_notifications.setdefault(owner_id, []).append(
                        f"• `{nick}`: Промокод №{actual_index+1} (`{promo}`) — ❌ Ошибка: {error_msg}"
                    )

                is_critical = "данные не соответствуют формату" in error_msg.lower() or "не все поля заполнены верно" in error_msg.lower()

                if owner_id and res.get("screenshot") and os.path.exists(res["screenshot"]):
                    try:
                        await asyncio.wait_for(
                            client.send_photo(
                                chat_id=owner_id,
                                photo=res["screenshot"],
                                caption=f"❌ Ошибка ввода промокода №{actual_index+1} для `{nick}`:\n`{error_msg}`",
                                parse_mode=ParseMode.MARKDOWN
                            ),
                            timeout=10.0
                        )
                    except Exception as photo_ex:
                        logger.warning(f'Не удалось отправить скриншот: {photo_ex}')
                if is_critical:
                    stopped_by_error = True
                    stopped_error_msg = f"Форма №{actual_index+1} / `{error_msg}`"
                    logger.warning(f'Активация промокодов остановлена из-за ошибки: {error_msg}')
                    return False
            return not promo_cancel_requested

        task_completed = False
        try:
            for _form_idx, (num_index, promo, link) in enumerate(active_forms):
                if promo_cancel_requested or stopped_by_error:
                    break
                if super_puck and hasattr(engine, 'engines'):
                    batch_size = engine.num_drivers
                    for i in range(0, len(nicks), batch_size):
                        if promo_cancel_requested or stopped_by_error:
                            break
                        micro_chunk = nicks[i:i + batch_size]
                        results = await asyncio.to_thread(
                            engine.submit_batch, micro_chunk, promo, link, num_index,
                            check_cache=lambda n, t: promo_cache.is_sent(n, t)
                        )

                        failed_chunk = []
                        failed_indices = []
                        for idx, (_nick, res) in enumerate(zip(micro_chunk, results)):
                            err_msg = res.get("error", "")
                            is_critical = "данные не соответствуют формату" in err_msg.lower() or "не все поля заполнены верно" in err_msg.lower()
                            if not res.get("success") and not is_critical and not res.get("uncertain"):
                                failed_chunk.append(_nick)
                                failed_indices.append(idx)
                        if failed_chunk and not promo_cancel_requested:
                            logger.info(f'Повтор обработки группы из {len(failed_chunk)}: {failed_chunk}')
                            await asyncio.sleep(1.0)
                            retry_results = await asyncio.to_thread(
                                engine.submit_batch, failed_chunk, promo, link, num_index,
                                check_cache=lambda n, t: promo_cache.is_sent(n, t)
                            )
                            for idx, res in zip(failed_indices, retry_results):
                                results[idx] = res
                        for nick, res in zip(micro_chunk, results):
                            if not await process_one_result(nick, res, num_index, promo, link):
                                break
                        await asyncio.sleep(0.05)
                else:
                    for nick in nicks:
                        if promo_cancel_requested or stopped_by_error:
                            break
                        max_retries = 2
                        for attempt in range(max_retries):
                            res = await asyncio.to_thread(
                                engine.submit_promo, nick, promo, link, num_index,
                                check_cache=lambda n, t: promo_cache.is_sent(n, t)
                            )
                            is_success = res.get("success", False)
                            is_uncertain = res.get("uncertain", False)
                            err_msg = res.get("error", "")
                            is_critical = "данные не соответствуют формату" in err_msg.lower() or "не все поля заполнены верно" in err_msg.lower()
                            if is_success or is_uncertain or is_critical or promo_cancel_requested or (attempt == max_retries - 1):
                                await process_one_result(nick, res, num_index, promo, link)
                                break
                            else:
                                logger.warning(f'Повтор промокода {promo} для {nick} (попытка {attempt + 2}/{max_retries}) из-за ошибки: {err_msg}')
                                await asyncio.sleep(1.0)
                        await asyncio.sleep(0.05)
                if stopped_by_error or promo_cancel_requested:
                    break
            task_completed = bool(
                not promo_cancel_requested and not stopped_by_error and failed_count == 0
            )
        except Exception as ex:
            logger.error(f'Ошибка в задаче промокодов: {ex}')
            await client.send_message(admin_tg_id, f"❌ **Ошибка в задаче ввода промокодов**: {ex}")
            task_completed = False
        finally:
            promo_activation_in_progress = False
            promo_cancel_requested = False
            close_method = engine.close_all if hasattr(engine, "close_all") else engine.close_driver
            await asyncio.to_thread(close_method)
            promo_cache.flush()

        # Отправка персональных уведомлений владельцам персонажей
        for owner_id, lines in user_notifications.items():
            if not owner_id or not lines:
                continue
            try:
                report_text = "🎁 **Итоги активации промокодов Rebirth:**\n\n" + "\n".join(lines[:30])
                if len(lines) > 30:
                    report_text += f"\n\n...и ещё {len(lines) - 30} записей (смотрите в разделе Промокоды)."
                await asyncio.wait_for(
                    client.send_message(owner_id, report_text[:4000], parse_mode=ParseMode.MARKDOWN),
                    timeout=8.0,
                )
            except Exception as notify_err:
                logger.warning(f'Не удалось отправить отчёт промокодов пользователю {owner_id}: {notify_err}')

        elapsed_total = int(time.time() - start_time)
        elapsed_str = f"{elapsed_total // 60:02d}:{elapsed_total % 60:02d}"
        if stopped_by_error:
            summary = (
                f"⚠️ **Авто-ввод промокодов остановлен (критическая ошибка)**{mode_text}\n\n"
                f"🛑 **Причина:** {stopped_error_msg}\n"
                f"⏱ **Время работы:** `{elapsed_str}`\n"
                f"✅ Успешно: `{success_count}` | ❌ Ошибок: `{failed_count}` | 🔄 Пропущено: `{skipped_count}`"
            )
        else:
            summary = (
                f"🏁 **Авто-ввод промокодов завершён**{mode_text}\n\n"
                f"⏱ **Общее время:** `{elapsed_str}`\n"
                f"✅ Успешно: `{success_count}` | ❌ Ошибок: `{failed_count}` | 🔄 Пропущено: `{skipped_count}`"
            )
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("⚙️ Админка Промокодов", callback_data="admin_promocodes")],
            [InlineKeyboardButton("📋 История сегодня", callback_data="promo_history_today")]
        ])
        if status_msg_id:
            try:
                await asyncio.wait_for(
                    client.edit_message_text(
                        chat_id=admin_tg_id,
                        message_id=status_msg_id,
                        text=summary,
                        reply_markup=keyboard,
                        parse_mode=ParseMode.MARKDOWN
                    ),
                    timeout=5.0
                )
                return task_completed
            except Exception:
                pass
        try:
            await asyncio.wait_for(
                client.send_message(admin_tg_id, summary, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN),
                timeout=5.0
            )
        except Exception:
            pass
        return task_completed

# ─── SETUP ───

def setup_handlers(app: Client):

    # Все команды и сообщения обрабатываются только в приватных диалогах (ЛС)

    # чтобы бот не реагировал на сообщения в группах и супергруппах (например, группе гильдии)
    app.on_message(filters.command("start") & filters.private)(cmd_start)
    app.on_message(filters.command("admin") & filters.private)(cmd_admin)
    app.on_message(filters.command("me") & filters.private)(cmd_me)
    app.on_message(filters.command("link_account") & filters.private)(cmd_link_account)
    app.on_message(filters.command("my_votes") & filters.private)(cmd_my_votes)
    app.on_message(filters.command("proof") & filters.private)(cmd_proof)
    app.on_callback_query()(handle_callback)
    app.on_message(filters.text & ~filters.command("") & filters.private)(handle_text_message)
    app.on_message(filters.document & filters.private)(handle_document)
    app.on_message(filters.photo & filters.private)(handle_photo)
