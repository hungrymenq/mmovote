"""Один обновляемый отчёт на получателя и день, с безопасной пагинацией."""
import asyncio
import html
import logging
import time
from datetime import datetime, timedelta

from pyrogram.enums import ParseMode
from pyrogram.errors import FloodWait, MessageIdInvalid, MessageNotModified
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

logger = logging.getLogger('mmovote.reports')
_locks = {}
_updated = {}
PAGE_SIZE = 18
LABELS = {
    'confirmed': '✅ Подтверждён', 'already_voted': 'ℹ️ Уже голосовал',
    'submitted': '⏳ Отправлен, ждёт проверки', 'uncertain': '⚠️ Проверяем отправку',
    'attempted': '❌ Сбой голосования', 'rejected': '❌ Не найден в истории',
    'duplicate': 'ℹ️ Повтор учтён отдельно', 'running': '⚙️ Голосуем',
    'sending': '⚙️ Отправляем', 'pending': '🕓 В очереди', 'cancelled': '⏹ Отменено',
    'disabled': '⏸ Аккаунт приостановлен', 'no_subscription': '⏸ Нет активной подписки',
    'check_failed': '⚠️ Ошибка проверки, отправка сохранена',
    'waiting_previous': '⏳ Проверяем предыдущую отправку',
    'deferred': '🌐 Ждём рабочий прокси',
    'account_banned': '🚫 Аккаунт заблокирован MMOTOP; повторы остановлены',
    'account_error': '⛔ Проверьте почту и пароль; повторы остановлены',
    'unactivated': '📧 Подтвердите почту MMOTOP; повторы остановлены',
    'login_paused': '⏸ Вход в MMOTOP приостановлен',
    'vote_paused': '⏸ Отправка голосов приостановлена',
}

WAITING_STATUSES = ('submitted', 'uncertain', 'check_failed')
ERROR_STATUSES = ('attempted', 'rejected', 'account_banned', 'account_error', 'unactivated')


def _public_failure_reason(error, *, history=False):
    from services.login_guard import LOGIN_PAGE_MISSING, LOGIN_FORM_TIMEOUT, LOGIN_ACCESS_RESTRICTED
    if error in (LOGIN_PAGE_MISSING, LOGIN_FORM_TIMEOUT):
        return 'Вход: форма отсутствует'
    if error == LOGIN_ACCESS_RESTRICTED:
        return 'Вход: доступ ограничен MMOTOP'
    text = (error or '').casefold()
    if 'прокси' in text and any(marker in text for marker in ('нет рабочего', 'нет доступных')):
        return 'Подключение: нет рабочего прокси'
    if 'сертификат' in text or 'err_cert_' in text:
        return 'Подключение: ошибка сертификата'
    if history:
        if 'не удалось войти' in text:
            return 'Сверка: вход не удался'
        if 'не распознана' in text:
            return 'Сверка: таблица истории не распознана'
        return 'Сверка: не удалось прочитать историю'
    if 'страницу входа' in text:
        return 'Вход: страница не загрузилась'
    if 'пароля не найдено' in text or 'кнопка входа' in text:
        return 'Вход: форма неполная'
    if 'ошибка входа' in text or 'вход не удался' in text:
        return 'Вход: авторизация не завершилась'
    if 'страницу голосования' in text:
        return 'Голосование: страница не загрузилась'
    if 'nickname' in text or 'никнейм' in text:
        return 'Голосование: не удалось заполнить ник'
    if 'vote button' in text or 'кнопку голосования' in text:
        return 'Голосование: форма недоступна'
    if 'chrome' in text or 'renderer' in text or 'браузер' in text:
        return 'Браузер: технический сбой'
    return 'Техническая ошибка; подробности в журнале'


def _row_caption(item, day):
    parts = [LABELS.get(item['status'], '🕓 В очереди')]
    if item.get('reason'):
        parts.append(item['reason'])
    if item.get('action_at') and item.get('action'):
        when = item['action_at']
        formatted = when.strftime('%H:%M' if when.date().isoformat() == day else '%d.%m %H:%M')
        parts.append(f"{item['action']} не раньше {formatted} МСК")
    return html.escape(' · '.join(parts))


def _is_report_admin(user_id) -> bool:
    """Проверить права администратора на серверной стороне."""
    if user_id is None:
        return False
    from config import ADMIN_IDS
    from db.models import is_admin
    return user_id in ADMIN_IDS or is_admin(user_id)


def report_rows(chat_id, day):
    """Администратор видит все актуальные аккаунты цикла, пользователь — только свои."""
    from db.models import get_db, get_now, get_setting
    from config import ADMIN_IDS, SERVER_ID
    from services.vote_timing import history_check_time, next_history_slot, next_vote_slot
    conn = get_db()
    admin = _is_report_admin(chat_id)
    now = get_now()
    is_today = day == now.date().isoformat()
    daily_time = get_setting('daily_vote_time', '01:00')
    clause = '' if admin else ' AND a.owner_tg_id=?'
    args = [] if admin else [chat_id]
    accounts = conn.execute(
        "SELECT a.id,a.email,a.nickname,a.server_id,a.owner_tg_id,a.status AS account_status,a.next_vote_allowed "
        "FROM accounts a WHERE a.deleted_at IS NULL "
        "AND LOWER(COALESCE(a.status,'')) NOT IN ('deleted','archived','archive')" + clause + " ORDER BY a.id",
        args,
    ).fetchall()
    if not accounts:
        return []

    confirmations = {
        (r['account_id'], r['server_id']): r
        for r in conn.execute(
            'SELECT account_id,server_id,vote_id FROM vote_confirmations WHERE vote_day=?',
            (day,),
        ).fetchall()
    }
    votes_by_acc_srv = {}
    for r in conn.execute(
        'SELECT account_id,server_id,status,error,check_error,voted_at,last_checked '
        'FROM votes WHERE substr(voted_at,1,10)=? ORDER BY id DESC',
        (day,),
    ).fetchall():
        votes_by_acc_srv.setdefault((r['account_id'], r['server_id']), r)
    tasks_by_key = {
        r['task_key']: r
        for r in conn.execute(
            "SELECT task_key,state,next_attempt_at,last_error,fail_attempts FROM task_queue WHERE kind='vote' AND substr(task_key,-10)=?",
            (day,),
        ).fetchall()
    }
    owners_by_id = {
        r['tg_id']: r
        for r in conn.execute('SELECT tg_id,status,subscription_until,trial_until,is_admin FROM users').fetchall()
    }

    result = []
    seen_ids = set()
    for a in accounts:
        if a['id'] in seen_ids:
            continue
        seen_ids.add(a['id'])
        account = dict(a)
        server = a['server_id'] or SERVER_ID
        confirmed = confirmations.get((a['id'], server))
        vote = votes_by_acc_srv.get((a['id'], server))
        task = tasks_by_key.get(f"vote:{a['id']}:{server}:{day}")
        status = 'confirmed' if confirmed else (vote['status'] if vote else 'pending')
        if not confirmed and not vote and a['account_status'] != 'active':
            status = 'disabled'
        owner = owners_by_id.get(a['owner_tg_id'])
        if not confirmed and not vote and status == 'pending' and owner and not (owner['is_admin'] or a['owner_tg_id'] in ADMIN_IDS):
            if owner['status'] != 'active' or not any(value and value.replace(' ','T') >= now.isoformat() for value in (owner['subscription_until'], owner['trial_until'])):
                status = 'no_subscription'
        if not confirmed and task and task['state'] in ('running', 'sending', 'cancelled', 'uncertain'):
            status = task['state']
        if not confirmed and status != 'cancelled' and vote and (vote['status'] == 'deferred' or
                (vote['status'] == 'attempted' and vote['error'] == 'нет доступных рабочих прокси')):
            status = 'deferred'
            if task and task['state'] in ('running', 'sending'):
                status = task['state']
        if not confirmed and vote and vote['check_error'] and vote['status'] in ('submitted', 'uncertain'):
            status = 'check_failed'
        check_vote = vote if vote and vote['status'] in ('submitted', 'uncertain') else None
        if not confirmed and status not in ('submitted', 'uncertain', 'check_failed', 'sending'):
            status = {'banned': 'account_banned', 'error': 'account_error',
                      'unactivated': 'unactivated'}.get(a['account_status'], status)
        reason = ''
        action = ''
        action_at = None
        import config
        max_fails = int(getattr(config, 'MAX_DAILY_FAIL_ATTEMPTS', 20))
        is_quarantined = bool(
            not confirmed
            and task
            and task['state'] == 'failed'
            and int(task['fail_attempts'] or 0) >= max_fails
        )
        if status == 'attempted':
            reason = _public_failure_reason(vote['error'] if vote else '')
            if is_quarantined:
                reason = f'{reason} · Карантин: требует ручного разбора' if reason else 'Карантин: требует ручного разбора'
        if status in WAITING_STATUSES and check_vote:
            if check_vote['check_error']:
                check_reason = _public_failure_reason(check_vote['check_error'], history=True)
                reason = f'{reason} · {check_reason}' if reason else check_reason
            if a['account_status'] == 'active':
                due = history_check_time(check_vote['voted_at'], check_vote['last_checked'], check_vote['check_error'])
                action_at = next_history_slot(max(due, now))
                action = 'сверка'
            else:
                reason = f'{reason} · Проверьте доступ к аккаунту' if reason else 'Проверьте доступ к аккаунту'
        if is_today and status in ('pending', 'attempted', 'deferred') and not is_quarantined:
            cooldown_at = None
            if a['next_vote_allowed']:
                try:
                    parsed = datetime.fromisoformat(a['next_vote_allowed'])
                    if parsed > now:
                        cooldown_at = parsed
                except ValueError:
                    pass
            task_due = datetime.fromisoformat(task['next_attempt_at']) if task and task['next_attempt_at'] else now
            action_at = next_vote_slot(max(now, task_due, cooldown_at or now), daily_time)
            action = 'запуск по расписанию' if status == 'pending' else 'повтор'
        account.update(status=status, reason=reason, action=action, action_at=action_at)
        result.append(account)
    return result


def render_report(items, day, page=0, admin=True, health=None):
    pages = max(1, (len(items) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(0, min(int(page), pages - 1))
    counts = {status: sum(item['status'] == status for item in items) for status in LABELS}
    title = 'Голосование — общий список' if admin else 'Голосование — мои аккаунты'
    lines = [f'📋 {title}', f'📅 {day} · время МСК · аккаунтов: {len(items)}', '',
             f"✅ Подтверждено: {counts['confirmed']} · ⏳ Ожидают: {sum(counts[s] for s in WAITING_STATUSES)}",
             f"ℹ️ Уже голосовали: {counts['already_voted']} · ❌ Ошибок: {sum(counts[s] for s in ERROR_STATUSES)}", '']
    if counts['deferred']:
        lines.extend([f"🌐 Без рабочего прокси: {counts['deferred']}. Голосование ещё не отправлено; будет повтор.", ''])
        pool = (health or {}).get('proxy_pool') or {}
        if pool:
            lines.extend([f"Пул на {html.escape(pool.get('at','')[11:16])} МСК: {pool.get('safe',0)} доступных групп IP, нужно {pool.get('target',0)}.", ''])
    start = page * PAGE_SIZE + 1
    for idx, item in enumerate(items[page * PAGE_SIZE:(page + 1) * PAGE_SIZE], start=start):
        label = html.escape((item.get('nickname') or item['email'])[:48])
        lines.append(f"{idx}. {label} — {_row_caption(item, day)}")
    if not items:
        lines.append('Аккаунтов пока нет.')
    from db.models import get_now
    lines.extend(['', f'Аккаунтов: {len(items)} · страница {page + 1}/{pages}',
                  f'Обновлено: {get_now():%H:%M} МСК',
                  'Время указано с учётом пауз. Если браузер занят, действие выполнится позже.'])
    controls = []
    if page:
        controls.append(InlineKeyboardButton('◀', callback_data=f'vote_report:{day}:{page-1}'))
    controls.append(InlineKeyboardButton('🔄 Обновить', callback_data=f'vote_report:{day}:{page}'))
    if page + 1 < pages:
        controls.append(InlineKeyboardButton('▶', callback_data=f'vote_report:{day}:{page+1}'))
    keyboard = InlineKeyboardMarkup([controls, [InlineKeyboardButton(
        '📊 Админ-панель' if admin else '👤 Личный кабинет',
        callback_data='admin_panel' if admin else 'user_cabinet')]])
    return '\n'.join(lines), keyboard, page


async def refresh_report(client, chat_id, day=None, force=False, page=None):
    from db.models import get_db, get_now
    if not _is_report_admin(chat_id):
        conn = get_db()
        conn.execute('DELETE FROM report_messages WHERE chat_id=?', (chat_id,))
        conn.commit()
        return False
    day = day or get_now().date().isoformat()
    key = (chat_id, day)
    lock = _locks.setdefault(key, asyncio.Lock())
    async with lock:
        if not force and time.monotonic() - _updated.get(key, 0) < 2:
            return True
        conn = get_db()
        stored = conn.execute('SELECT * FROM report_messages WHERE chat_id=? AND report_day=?', key).fetchone()
        selected_page = page if page is not None else (stored['page'] if stored else 0)
        from services.health import verification_health
        text, keyboard, selected_page = render_report(report_rows(chat_id, day), day, selected_page,
                                                      True, verification_health(day))
        if stored and stored['last_text'] == text and stored['page'] == selected_page and page is None:
            _updated[key] = time.monotonic()
            return True
        message_id = stored['message_id'] if stored else None
        try:
            if message_id:
                try:
                    await client.edit_message_text(chat_id, message_id, text, reply_markup=keyboard, parse_mode=ParseMode.HTML)
                except MessageNotModified:
                    pass
                except MessageIdInvalid:
                    message_id = None
            if not message_id:
                message = await client.send_message(chat_id, text, reply_markup=keyboard, parse_mode=ParseMode.HTML)
                message_id = message.id
        except FloodWait as error:
            # Следующее событие снова обновит список; новые сообщения не создаём.
            logger.warning('Telegram ограничил обновление отчёта на %s секунд', error.value)
            _updated[key] = time.monotonic() + min(error.value, 60)
            return False
        except Exception:
            logger.exception('Не удалось обновить общий отчёт')
            return False
        conn.execute("""
            INSERT INTO report_messages(chat_id,report_day,message_id,page,last_text) VALUES (?,?,?,?,?)
            ON CONFLICT(chat_id,report_day) DO UPDATE SET message_id=excluded.message_id,
            page=excluded.page,last_text=excluded.last_text
        """, (chat_id, day, message_id, selected_page, text))
        conn.commit()
        _updated[key] = time.monotonic()
        return True


async def _send_personal_vote_notices(client, chat_id, items, day):
    """Отправить обычному пользователю персональные уведомления только по его аккаунтам."""
    from db.models import get_setting, set_setting
    single = len(items) == 1
    for item in items:
        if item['status'] in ('pending', 'running', 'sending'):
            continue
        marker = (
            f"vote_notice:{chat_id}:{day}:{item['status']}"
            if single
            else f"vote_notice:{chat_id}:{item['id']}:{day}:{item['status']}"
        )
        if get_setting(marker):
            continue
        label = html.escape((item.get('nickname') or item['email'])[:80])
        text = f"<b>{_row_caption(item, day)}</b>\nАккаунт: {label}\n📅 {day}, МСК"
        try:
            await client.send_message(
                chat_id,
                text,
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton('👤 Личный кабинет', callback_data='user_cabinet')]]),
            )
            set_setting(marker, '1')
        except Exception:
            logger.exception('Не удалось отправить персональный статус владельцу аккаунта')


async def publish_vote_updates(client, accounts, force=False, day=None):
    """Обновлять админские общие списки и персональные уведомления владельцам."""
    from config import ADMIN_IDS
    from db.models import get_db, get_now
    conn = get_db()
    day = day or get_now().date().isoformat()
    admin_ids = set(ADMIN_IDS) | {r[0] for r in conn.execute("SELECT tg_id FROM users WHERE is_admin=1 AND status='active'")}
    recipients = admin_ids | {a['owner_tg_id'] for a in accounts if a.get('owner_tg_id')}
    for chat_id in sorted(recipients):
        if chat_id in admin_ids or _is_report_admin(chat_id):
            await refresh_report(client, chat_id, day, force=force)
            continue
        items = report_rows(chat_id, day)
        if not items:
            continue
        await _send_personal_vote_notices(client, chat_id, items, day)


async def notify_manual_verification(client):
    """Глобальные паузы отключены; уведомление не отправляется."""
    return


async def handle_report_callback(client, callback):
    from datetime import date
    user_id = getattr(getattr(callback, 'from_user', None), 'id', None)
    if not _is_report_admin(user_id):
        await callback.answer('⛔ Доступно только администратору', show_alert=True)
        return
    try:
        _, day, page = callback.data.split(':')
        date.fromisoformat(day)
        page = max(0, int(page))
    except (ValueError, TypeError):
        await callback.answer('Некорректная страница отчёта', show_alert=True)
        return
    # Отчёт в личном чате нельзя открыть от имени другого получателя.
    if callback.message.chat.id != user_id:
        await callback.answer('Откройте отчёт в личном чате с ботом', show_alert=True)
        return
    await refresh_report(client, user_id, day, force=True, page=page)
    await callback.answer()


async def refresh_saved_reports(client):
    """После исправления/перезапуска освежить прежние админские сообщения без новых копий."""
    from datetime import timedelta
    from db.models import get_db, get_now
    conn = get_db()
    cutoff = (get_now()-timedelta(days=3)).date().isoformat()
    rows = conn.execute('SELECT chat_id,report_day FROM report_messages WHERE report_day>=?', (cutoff,)).fetchall()
    for row in rows:
        if not _is_report_admin(row['chat_id']):
            conn.execute('DELETE FROM report_messages WHERE chat_id=?', (row['chat_id'],))
            conn.commit()
            continue
        await refresh_report(client, row['chat_id'], row['report_day'], force=True)
