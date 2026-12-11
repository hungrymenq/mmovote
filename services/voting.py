"""Один путь голосования для расписания, Telegram и командной строки."""
import heapq
import logging

logger = logging.getLogger('mmovote.voting')


class VoteCarousel:
    """Приоритетная карусель попыток голосования с суточным карантином по реальным ошибкам."""

    def __init__(self, accounts, *, max_fail_attempts=None, max_deferred_rounds=3, ignore_existing_quarantine=False):
        import config
        from db.models import get_db, get_now

        self.max_fail_attempts = int(
            max_fail_attempts if max_fail_attempts is not None
            else getattr(config, 'MAX_DAILY_FAIL_ATTEMPTS', 20)
        )
        self.max_deferred_rounds = None if max_deferred_rounds is None else max(1, int(max_deferred_rounds))
        self.accounts_order = []
        self._accounts = {}
        self.done_set = set()
        self.quarantine_set = set()
        self.deferred_exhausted_set = set()
        self.fail_attempts = {}
        self.deferred_counts = {}
        self.latest_results = {}
        self.cancelled = False
        self._seq = 0
        self._heap = []

        day = get_now().date().isoformat()
        conn = get_db()
        day_tasks = {} if ignore_existing_quarantine else {
            r['task_key']: r
            for r in conn.execute(
                "SELECT task_key,state,fail_attempts FROM task_queue WHERE kind='vote' AND substr(task_key,-10)=?",
                (day,),
            ).fetchall()
        }

        for acc in accounts:
            acc_id = acc['id']
            if acc_id in self._accounts:
                continue
            self.accounts_order.append(acc_id)
            self._accounts[acc_id] = acc
            server = str(acc.get('server_id') or config.SERVER_ID)
            task = day_tasks.get(f"vote:{acc_id}:{server}:{day}")
            initial_fails = int(task['fail_attempts'] or 0) if task and task['state'] == 'failed' else 0
            self.fail_attempts[acc_id] = initial_fails
            self.deferred_counts[acc_id] = 0
            if initial_fails >= self.max_fail_attempts:
                self.quarantine_set.add(acc_id)
                self.latest_results[acc_id] = {
                    'success': False,
                    'skipped': True,
                    'quarantined': True,
                    'error': 'Аккаунт в карантине: требует ручного разбора',
                }
                continue
            self._push(acc_id)

    def _push(self, acc_id):
        priority = self.fail_attempts[acc_id] + self.deferred_counts[acc_id]
        self._seq += 1
        heapq.heappush(self._heap, (priority, self._seq, acc_id))

    def has_pending(self) -> bool:
        return bool(self._heap) and not self.cancelled

    def pop_next(self):
        while self._heap and not self.cancelled:
            _prio, _seq, acc_id = heapq.heappop(self._heap)
            if acc_id in self.done_set or acc_id in self.quarantine_set or acc_id in self.deferred_exhausted_set:
                continue
            return self._accounts[acc_id]
        return None

    @property
    def completed_count(self) -> int:
        return len(self.done_set | self.quarantine_set | self.deferred_exhausted_set)

    def record_result(self, account, result, is_cancelled=None):
        acc_id = account['id']
        self.latest_results[acc_id] = result
        if (is_cancelled and is_cancelled()) or result.get('cancelled') or result.get('error') == 'Отменено пользователем':
            self.cancelled = True
            return 'cancelled'

        if (
            result.get('success')
            or result.get('confirmed')
            or result.get('already_voted')
            or result.get('awaiting_confirm')
            or result.get('task_state') in ('awaiting_confirm', 'completed', 'uncertain')
            or result.get('skipped')
        ):
            self.done_set.add(acc_id)
            return 'done'

        if (
            result.get('deferred')
            or result.get('task_state') == 'deferred'
            or result.get('error') == 'нет доступных рабочих прокси'
        ):
            self.deferred_counts[acc_id] += 1
            if self.max_deferred_rounds is None or self.deferred_counts[acc_id] < self.max_deferred_rounds:
                self._push(acc_id)
                return 'requeued_deferred'
            self.deferred_exhausted_set.add(acc_id)
            return 'deferred_limit'

        from db.models import account_vote_unavailable
        if account_vote_unavailable(acc_id):
            self.done_set.add(acc_id)
            return 'unavailable'

        self.fail_attempts[acc_id] += 1
        if self.fail_attempts[acc_id] >= self.max_fail_attempts:
            self.quarantine_set.add(acc_id)
            result['quarantined'] = True
            logger.warning(
                "Аккаунт №%s (%s) — %s ошибок, переведён в карантин и требует ручного разбора",
                acc_id, account.get('email', ''), self.fail_attempts[acc_id],
            )
            return 'quarantined'

        self._push(acc_id)
        return 'requeued_failed'

    def ordered_results(self) -> list[dict]:
        return [
            self.latest_results.get(acc_id, {'success': False, 'error': 'Отменено пользователем', 'cancelled': True})
            for acc_id in self.accounts_order
        ]


def run_vote(account, is_cancelled=None, proxy_wait_timeout=None, force_proxy_wait=False):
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
            run_kwargs = dict(
                email=account['email'], password=account['password'],
                nickname=account.get('nickname', ''), proxy=account.get('proxy', ''),
                server_id=server, take_screenshot=False, is_cancelled=cancelled,
            )
            if proxy_wait_timeout is not None:
                run_kwargs['proxy_wait_timeout'] = proxy_wait_timeout
            if force_proxy_wait:
                run_kwargs['force_proxy_wait'] = True
            result = engine.run_account(**run_kwargs)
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
