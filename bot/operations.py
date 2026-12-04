"""Отдельный раздел состояния сервиса, оплаты и ручного разбора отправок."""
import html
import json
from decimal import Decimal, InvalidOperation
from pyrogram.enums import ParseMode
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup


async def operations_callback(client, callback):
    from db.models import get_db, get_now, get_setting, is_admin, set_setting, add_audit_log
    import config
    user_id = callback.from_user.id
    if user_id not in config.ADMIN_IDS and not is_admin(user_id):
        await callback.answer('Доступно только администратору', show_alert=True)
        return
    conn = get_db()
    data = callback.data
    back = InlineKeyboardButton('◀ Назад', callback_data='operations_status')
    if data == 'operations_report':
        from bot.vote_reports import refresh_report
        await refresh_report(client, user_id, force=True)
        await callback.answer('Общий список обновлён')
        return
    if data.startswith('operations_payment_'):
        target = int(data.rsplit('_', 1)[1])
        set_setting(f'waiting_payment_amount_{user_id}', str(target))
        await callback.message.edit_text('💰 Отправьте сумму и валюту, например: <code>350 голда</code>.\n'
                                         'Будет дополнена последняя запись активации/продления подписки.',
                                         parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup([[back]]))
        await callback.answer()
        return
    if data.startswith('operations_review_done_'):
        vote_id = int(data.rsplit('_', 1)[1])
        conn.execute('UPDATE votes SET review_needed=0 WHERE id=?', (vote_id,))
        conn.commit()
        add_audit_log(user_id, 'duplicate_vote_reviewed', f'vote_id={vote_id}; исходные факты сохранены', admin_id=user_id)
        await callback.answer('Отмечено как просмотренное; голос не переписан')
        callback.data = 'operations_reviews'
        await operations_callback(client, callback)
        return
    if data.startswith('operations_resolve_'):
        _, _, task_id, action = data.split('_')
        task = conn.execute("SELECT * FROM task_queue WHERE id=? AND kind='promo' AND state='uncertain'", (int(task_id),)).fetchone()
        if not task or action not in ('confirmed', 'retry'):
            await callback.answer('Отправка уже разобрана или не найдена', show_alert=True)
            return
        payload = json.loads(task['payload'])
        conn.execute('BEGIN IMMEDIATE')
        # Повтор разрешается только явной кнопкой администратора для одной операции.
        changed = conn.execute("UPDATE task_queue SET state=?,next_attempt_at=NULL,updated_at=? WHERE id=? AND state='uncertain'",
                               ('completed' if action == 'confirmed' else 'pending', get_now().isoformat(), task['id']))
        if changed.rowcount:
            conn.execute("UPDATE promo_history SET status=? WHERE nick_id=? AND tab_index=? AND promo=? AND status='uncertain'",
                         ('success' if action == 'confirmed' else 'retry_authorized', task['target_id'], payload['tab_index'], payload['promo']))
        conn.commit()
        add_audit_log(user_id, 'promo_send_resolved', f"task_id={task['id']}, решение={action}", admin_id=user_id)
        from bot.handlers import promo_cache
        promo_cache.load(force=True)
        await callback.message.edit_text('Решение сохранено. Разрешённый повтор выполнится при следующем запуске промокодов.',
                                         reply_markup=InlineKeyboardMarkup([[back]]))
        await callback.answer()
        return
    if data.startswith('operations_promo_task_'):
        task_id = int(data.rsplit('_', 1)[1])
        task = conn.execute("SELECT payload FROM task_queue WHERE id=? AND kind='promo' AND state='uncertain'", (task_id,)).fetchone()
        if not task:
            await callback.answer('Задача уже разобрана', show_alert=True)
            return
        payload = json.loads(task['payload'])
        text = (f"⚠️ <b>{html.escape(payload['nick'])}, форма №{payload['tab_index']+1}</b>\n\n"
                'Бот нажал отправку, но не получил надёжного результата. Проверьте результат вручную.\n'
                'Разрешение повтора может создать дубликат, если первая отправка уже прошла.')
        buttons = [[InlineKeyboardButton('✅ Подтверждаю отправку', callback_data=f'operations_resolve_{task_id}_confirmed')],
                   [InlineKeyboardButton('🔁 Подтверждаю повтор этой формы', callback_data=f'operations_resolve_{task_id}_retry')], [back]]
    elif data == 'operations_reviews':
        votes = conn.execute('SELECT id,account_id,substr(voted_at,1,10) AS day FROM votes WHERE review_needed=1 ORDER BY id LIMIT 15').fetchall()
        text = '📋 <b>Исторические повторные подтверждения</b>\n\n'
        text += 'Эти записи сохранены для диагностики и не увеличивают уникальный дневной результат. Кнопка отмечает запись просмотренной, не меняя исходный факт.\n'
        buttons = []
        for vote in votes:
            buttons.append([InlineKeyboardButton(f"✓ Запись {vote['id']} · аккаунт {vote['account_id']} · {vote['day']}", callback_data=f"operations_review_done_{vote['id']}")])
        if not votes:
            text += '\nВсе пометки просмотрены.'
        buttons.append([back])
    elif data == 'operations_promos':
        tasks = conn.execute("SELECT id,payload FROM task_queue WHERE kind='promo' AND state='uncertain' ORDER BY id LIMIT 20").fetchall()
        text = '⚠️ <b>Отправки промокодов для ручной проверки</b>\nПоказаны первые 20 ожидающих задач.'
        buttons = []
        for task in tasks:
            payload = json.loads(task['payload'])
            buttons.append([InlineKeyboardButton(f"{payload['nick'][:40]} · форма {payload['tab_index']+1}", callback_data=f"operations_promo_task_{task['id']}")])
        if not tasks:
            text += '\nНеопределённых отправок нет.'
        buttons.append([back])
    else:
        tasks = {r['state']: r['n'] for r in conn.execute('SELECT state,COUNT(*) n FROM task_queue GROUP BY state')}
        funnel = {r['event']: r['n'] for r in conn.execute('SELECT event,COUNT(*) n FROM product_events GROUP BY event')}
        review = conn.execute('SELECT COUNT(*) FROM votes WHERE review_needed=1').fetchone()[0]
        from services.health import verification_health
        health = verification_health()
        text = ('🧰 <b>Состояние MMOVote</b>\n\n'
                f"🕓 Очередь: {tasks.get('pending',0)} · ⚙️ Выполняются: {tasks.get('running',0)+tasks.get('sending',0)}\n"
                f"⚠️ Требуют проверки: {tasks.get('uncertain',0)}\n"
                f"📋 Старые подтверждения для разбора: {review}\n"
                f"💾 Последняя проверенная копия: {html.escape(get_setting('last_successful_backup','ещё не создана'))}\n"
                f"🔍 Последнее завершение проверки: {html.escape(get_setting('last_completed_verify_job','нет данных'))}\n"
                f"✅ Последнее подтверждение: {html.escape(get_setting('last_confirmed_vote_at','после обновления ещё не было'))}\n"
                f"⚠️ Ошибок проверки: {health['errors']} · ожидание более 6 часов: {health['overdue']}\n"
                f"{html.escape(health['warning'])}\n\n"
                '<b>Путь пользователя, начиная с установки обновления:</b>\n'
                f"Старт: {funnel.get('started',0)} → аккаунт: {funnel.get('account_added',0)} → "
                f"первое подтверждение: {funnel.get('first_vote_confirmed',0)} → подписка: {funnel.get('subscribed',0)}\n\n"
                'Суммы оплаты записываются в карточке пользователя. Неизвестная сумма не считается выручкой.')
        buttons = [[InlineKeyboardButton('📋 Голосование сегодня', callback_data='operations_report')],
                   [InlineKeyboardButton('⚠️ Разобрать промокоды', callback_data='operations_promos')],
                   [InlineKeyboardButton('📋 Исторические повторы', callback_data='operations_reviews')],
                   [InlineKeyboardButton('◀ Админ-панель', callback_data='admin_panel')]]
    await callback.message.edit_text(text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode=ParseMode.HTML)
    await callback.answer()


async def handle_payment_amount(client, message):
    from db.models import get_setting, set_setting, get_db, is_admin, add_audit_log
    import config
    user_id = message.from_user.id
    pending = get_setting(f'waiting_payment_amount_{user_id}')
    if not pending:
        return False
    if user_id not in config.ADMIN_IDS and not is_admin(user_id):
        return False
    parts = message.text.strip().split(maxsplit=1)
    try:
        amount = Decimal(parts[0].replace(',', '.'))
        if not amount.is_finite() or amount <= 0 or amount > Decimal('1000000000') or len(parts) != 2 or not 1 <= len(parts[1]) <= 20:
            raise ValueError()
    except (InvalidOperation, ValueError, IndexError):
        await message.reply('Введите положительную сумму и валюту, например: 350 голда.')
        return True
    conn = get_db()
    cursor = conn.execute('UPDATE subscription_payments SET amount=? WHERE id=(SELECT MAX(id) FROM subscription_payments WHERE user_id=?)',
                          (f'{amount} {parts[1]}', int(pending)))
    conn.commit()
    set_setting(f'waiting_payment_amount_{user_id}', '')
    if cursor.rowcount:
        add_audit_log(int(pending), 'payment_amount_recorded', 'Сумма последнего периода записана', admin_id=user_id)
        await message.reply('Сумма сохранена в истории оплаты.')
    else:
        await message.reply('Сначала активируйте или продлите подписку этому пользователю.')
    return True
