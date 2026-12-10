"""Один путь голосования для расписания, Telegram и командной строки."""
import logging

logger = logging.getLogger('mmovote.voting')


def run_vote(account, is_cancelled=None):
    from db.models import get_db, get_now, get_account, save_vote_result, vote_block_reason, account_vote_unavailable
    from db.runtime import claim_task, begin_send, finish_task
    from engine.voter import VoteEngine
    import config
    started_day = get_now().date()
    unavailable = account_vote_unavailable(account['id'])
    if unavailable:
        logger.info('Аккаунт №%s пропущен: %s', account['id'], unavailable)
        return {'success': False, 'skipped': True, 'error': unavailable}
    account = get_account(account['id'])
    if not account:
        return {'success': False, 'skipped': True, 'error': 'Аккаунт удалён'}
    day = started_day.isoformat()
    server = str(account.get('server_id') or config.SERVER_ID)
    conn = get_db()
    block = vote_block_reason(account['id'], server)
    if block == 'confirmed':
        return {'success': True, 'already_voted': True, 'skipped': True, 'confirmed': True}
    if block == 'cooldown':
        return {'success': True, 'already_voted': True, 'skipped': True,
                'error': 'Аккаунт на индивидуальном кулдауне до разрешения сайта'}
    if block in ('awaiting_confirm', 'uncertain'):
        return {'success': True, 'skipped': True, 'awaiting_confirm': True,
                'error': 'Голос уже отправлен и ожидает сверки в ЛК'}
    if block == 'running':
        return {'success': False, 'skipped': True, 'uncertain': True,
                'error': 'Отправка уже выполняется; повторный запуск пропущен'}
    task = claim_task(
        f"vote:{account['id']}:{server}:{day}",
        'vote',
        account['id'],
        {'server_id': server, 'nickname': account.get('nickname', '')},
        allow_unconfirmed=False,
        ignore_backoff=True,
    )
    if not task:
        return {'success': False, 'skipped': True, 'uncertain': True,
                'error': 'Отправка уже выполнена или выполняется; повторный запуск пропущен'}
    engine = VoteEngine(server_id=server)
    def before_submit():
        reason = account_vote_unavailable(account['id'])
        if reason:
            raise RuntimeError(reason)
        begin_send(task['id'])
    engine.before_submit = before_submit
    def cancelled():
        return bool((is_cancelled and is_cancelled()) or account_vote_unavailable(account['id']))
    try:
        from utils.proxy_budget import ProxyBudget, proxy_budget_scope
        with proxy_budget_scope(ProxyBudget(cancelled=cancelled)):
            result = engine.run_account(
                email=account['email'], password=account['password'],
                nickname=account.get('nickname', ''), proxy=account.get('proxy', ''),
                server_id=server, take_screenshot=False, is_cancelled=cancelled,
            )
    except Exception as error:
        state = conn.execute('SELECT state FROM task_queue WHERE id=?', (task['id'],)).fetchone()['state']
        result = {'success': False, 'error': 'Сбой выполнения голосования', 'uncertain': state == 'sending'}
        logger.exception('Ошибка задачи голосования №%s', task['id'])
    finally:
        engine.close()
        from db.models import close_db
        close_db()
    result['task_id'] = task['id']
    if (not result.get('success') and not result.get('uncertain') and
            result.get('error') == 'нет доступных рабочих прокси'):
        result['deferred'] = True
    result['attempt_key'] = f"task:{task['id']}:{task['attempts']}"
    state = 'uncertain' if result.get('uncertain') else 'deferred' if result.get('deferred') else (
        'awaiting_confirm' if result.get('success') and not result.get('already_voted') else
        'completed' if result.get('success') else 'failed'
    )
    if not result.get('uncertain') and result.get('error') == 'Отменено пользователем':
        state = 'cancelled'
    result['task_state'] = state
    if config.USE_PROXY and result.get('proxy') and result.get('exit_ip') and state in ('awaiting_confirm', 'uncertain'):
        try:
            from db.models import claim_proxy_exit_ip
            claim_proxy_exit_ip(result['proxy'], result['exit_ip'])
        except Exception:
            logger.warning('Не удалось зафиксировать выходной IP %s после отправки', result.get('exit_ip'))
    try:
        save_vote_result(account, result, server_id=server)
    except Exception:
        # После отправки ошибка БД не даёт права снова нажать кнопку.
        finish_task(task['id'], 'uncertain' if state in ('awaiting_confirm', 'uncertain') else 'failed',
                    'Не удалось сохранить результат; требуется проверка')
        raise
    return result
