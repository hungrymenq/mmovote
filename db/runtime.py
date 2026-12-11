"""Устойчивая очередь, подтверждения и служебные данные без паролей."""
import json
import logging
import os
import sqlite3
from datetime import timedelta

logger = logging.getLogger("mmovote.runtime")


def migrate_runtime(conn):
    """Добавлять таблицы без удаления прежней истории."""
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS vote_confirmations (
            account_id INTEGER NOT NULL, server_id TEXT NOT NULL,
            vote_day TEXT NOT NULL, vote_id INTEGER NOT NULL,
            history_key TEXT NOT NULL DEFAULT '', confirmed_at TEXT NOT NULL,
            PRIMARY KEY(account_id, server_id, vote_day)
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_confirmation_history
            ON vote_confirmations(history_key) WHERE history_key<>'';
        CREATE TABLE IF NOT EXISTS task_queue (
            id INTEGER PRIMARY KEY, task_key TEXT NOT NULL UNIQUE,
            kind TEXT NOT NULL, target_id INTEGER NOT NULL DEFAULT 0,
            payload TEXT NOT NULL DEFAULT '{}', state TEXT NOT NULL DEFAULT 'pending',
            attempts INTEGER NOT NULL DEFAULT 0, fail_attempts INTEGER NOT NULL DEFAULT 0,
            owner_pid INTEGER,
            updated_at TEXT NOT NULL, next_attempt_at TEXT,
            started_at TEXT, finished_at TEXT, last_error TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS idx_task_state_next ON task_queue(state,next_attempt_at);
        CREATE TABLE IF NOT EXISTS report_messages (
            chat_id INTEGER NOT NULL, report_day TEXT NOT NULL,
            message_id INTEGER NOT NULL, page INTEGER NOT NULL DEFAULT 0,
            last_text TEXT NOT NULL DEFAULT '', PRIMARY KEY(chat_id,report_day)
        );
        CREATE TABLE IF NOT EXISTS proxy_ip_reservations (
            exit_ip TEXT PRIMARY KEY, exit_subnet TEXT NOT NULL,
            proxy TEXT NOT NULL, owner_pid INTEGER NOT NULL, owner_thread INTEGER NOT NULL, expires_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS subscription_payments (
            id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, admin_id INTEGER,
            plan TEXT NOT NULL, days INTEGER NOT NULL, amount TEXT,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS product_events (
            id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL,
            event TEXT NOT NULL, created_at TEXT NOT NULL,
            UNIQUE(user_id,event)
        );
    """)
    for table, column, definition in [
        ('votes', 'history_key', "TEXT NOT NULL DEFAULT ''"),
        ('votes', 'duplicate_of', 'INTEGER'),
        ('votes', 'review_needed', 'INTEGER NOT NULL DEFAULT 0'),
        ('votes', 'attempt_key', 'TEXT'),
        ('votes', 'check_error', "TEXT NOT NULL DEFAULT ''"),
        ('proxies', 'next_check_at', 'TEXT'),
        ('task_queue', 'fail_attempts', 'INTEGER NOT NULL DEFAULT 0'),
    ]:
        columns = {r[1] for r in conn.execute('PRAGMA table_info(' + table + ')')}
        if column not in columns:
            conn.execute('ALTER TABLE ' + table + ' ADD COLUMN ' + column + ' ' + definition)
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_vote_attempt_key ON votes(attempt_key) WHERE attempt_key IS NOT NULL")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_proxy_next_check ON proxies(status,next_check_at)")
    # Старые факты не меняем. Для будущих проверок закрепляем первое подтверждение.
    conn.execute("""
        INSERT OR IGNORE INTO vote_confirmations(account_id,server_id,vote_day,vote_id,confirmed_at)
        SELECT account_id,server_id,date(voted_at),MIN(id),COALESCE(MIN(confirmed_at),MIN(voted_at))
        FROM votes WHERE confirmed=1 GROUP BY account_id,server_id,date(voted_at)
    """)
    conn.execute("""
        UPDATE votes SET review_needed=1 WHERE confirmed=1 AND id NOT IN
        (SELECT vote_id FROM vote_confirmations)
    """)
    from db.models import get_now
    conn.execute("""
        UPDATE accounts SET votes_total=(
            SELECT COUNT(*) FROM vote_confirmations c JOIN votes v ON v.id=c.vote_id
            WHERE c.account_id=accounts.id AND COALESCE(v.already_voted,0)=0),
        votes_today=(SELECT COUNT(*) FROM vote_confirmations c JOIN votes v ON v.id=c.vote_id
            WHERE c.account_id=accounts.id AND c.vote_day=? AND COALESCE(v.already_voted,0)=0)
    """, (get_now().date().isoformat(),))
    conn.execute("INSERT OR IGNORE INTO schema_version(version) VALUES (3)")
    conn.execute("INSERT OR IGNORE INTO schema_version(version) VALUES (4)")
    conn.execute("INSERT OR IGNORE INTO schema_version(version) VALUES (5)")
    # Мягкое удаление устаревших SOCKS4-прокси: поддерживаются HTTP, HTTPS и SOCKS5 (через локальный шлюз).
    conn.execute(
        "DELETE FROM proxies WHERE lower(type)='socks4' "
        "OR lower(proxy) LIKE 'socks4://%'"
    )
    conn.execute(
        "DELETE FROM proxy_ip_reservations WHERE lower(proxy) LIKE 'socks4://%'"
    )
    conn.execute(
        "UPDATE accounts SET proxy='' WHERE lower(proxy) LIKE 'socks4://%'"
    )
    conn.execute("INSERT OR IGNORE INTO schema_version(version) VALUES (6)")
    conn.execute("INSERT OR IGNORE INTO schema_version(version) VALUES (7)")
    import hashlib
    for row in conn.execute("SELECT h.*,n.id AS current_nick_id FROM promo_history h JOIN promo_nicks n ON n.nick=h.nick WHERE h.status='uncertain'").fetchall():
        code_hash = hashlib.sha256(row['promo'].encode('utf-8')).hexdigest()
        task_key = f"promo:{row['current_nick_id']}:{row['tab_index']}:{code_hash}"
        payload = {'nick': row['nick'], 'tab_index': row['tab_index'], 'promo': row['promo'], 'link': row['link']}
        conn.execute("INSERT OR IGNORE INTO task_queue(task_key,kind,target_id,payload,state,updated_at) VALUES (?,'promo',?,?,'uncertain',?)",
                     (task_key, row['current_nick_id'], json.dumps(payload, ensure_ascii=False), row['sent_at']))
    conn.commit()


def repair_history_regression():
    """Однократно вернуть ложные октябрьские отказы только в чтение истории."""
    from db.models import get_db, get_now
    conn = get_db()
    marker = 'history_layout_recovery_20261016'
    try:
        conn.execute('BEGIN IMMEDIATE')
        if conn.execute('SELECT 1 FROM settings WHERE key=?', (marker,)).fetchone():
            conn.commit()
            return 0
        rows = conn.execute("""
            SELECT id,account_id,server_id,voted_at FROM votes
            WHERE status='rejected' AND confirmed=0 AND attempt_key IS NOT NULL
              AND voted_at>='2026-10-13T21:31:00' AND voted_at<'2026-10-16T23:59:59'
              AND error='Голос не найден в истории MMOTOP после нескольких проверок'
        """).fetchall()
        now = get_now().isoformat()
        for row in rows:
            conn.execute("UPDATE votes SET status='uncertain',error='',check_count=0,last_checked=NULL,"
                         "check_error='Повторная сверка после исправления формата истории' WHERE id=?", (row['id'],))
            conn.execute("UPDATE task_queue SET state='uncertain',owner_pid=NULL,updated_at=?,next_attempt_at=NULL,"
                         "last_error='Восстановлено после ошибки разбора истории' WHERE task_key=?",
                         (now, f"vote:{row['account_id']}:{row['server_id']}:{row['voted_at'][:10]}"))
        conn.execute('INSERT INTO audit_logs(user_id,action,details,created_at) VALUES (NULL,?,?,?)',
                     ('history_layout_recovery', json.dumps({'vote_ids': [r['id'] for r in rows],
                      'previous_status': 'rejected', 'previous_error': 'Голос не найден в истории MMOTOP после нескольких проверок'}, ensure_ascii=False), now))
        conn.execute('INSERT INTO settings(key,value) VALUES (?,?)', (marker, now))
        # Прежние метки означали лишь завершение цикла, поэтому не выдаём их за успех.
        conn.execute("DELETE FROM settings WHERE key IN ('last_successful_vote_job','last_successful_verify_job')")
        conn.commit()
        return len(rows)
    except Exception:
        conn.rollback()
        raise


def claim_task(task_key, kind, target_id, payload=None, *, allow_unconfirmed=False, ignore_backoff=False):
    """Атомарно взять безопасную задачу; выполняющуюся или заблокированную карантином не повторять."""
    import config
    from db.models import get_db, get_now
    conn = get_db()
    now = get_now().isoformat()
    max_fails = int(getattr(config, 'MAX_DAILY_FAIL_ATTEMPTS', 20))
    try:
        conn.execute('BEGIN IMMEDIATE')
        conn.execute("""
            INSERT OR IGNORE INTO task_queue(task_key,kind,target_id,payload,updated_at)
            VALUES (?,?,?,?,?)
        """, (task_key, kind, target_id, json.dumps(payload or {}, ensure_ascii=False), now))
        row = conn.execute('SELECT * FROM task_queue WHERE task_key=?', (task_key,)).fetchone()
        allowed_states = ('pending', 'failed', 'cancelled', 'deferred')
        if allow_unconfirmed:
            allowed_states = (*allowed_states, 'uncertain', 'awaiting_confirm')
        quarantined = (
            (not ignore_backoff)
            and row['kind'] == 'vote'
            and row['state'] == 'failed'
            and int(row['fail_attempts'] or 0) >= max_fails
        )
        backoff_blocked = (not ignore_backoff) and bool(row['next_attempt_at'] and row['next_attempt_at'] > now)
        if row['state'] not in allowed_states or quarantined or backoff_blocked:
            conn.commit()
            return None
        conn.execute("""
            UPDATE task_queue SET state='running',attempts=attempts+1,owner_pid=?,
            updated_at=?,started_at=?,finished_at=NULL,last_error='' WHERE id=?
        """, (os.getpid(), now, now, row['id']))
        row = dict(conn.execute('SELECT * FROM task_queue WHERE id=?', (row['id'],)).fetchone())
        conn.commit()
        return row
    except Exception:
        conn.rollback()
        raise


def recover_proxy_waits():
    """Старые отказы без прокси вернуть в очередь; факты голосования не менять."""
    from db.models import get_db, get_now
    conn = get_db()
    marker = 'proxy_wait_recovery_20261017'
    now = get_now().isoformat()
    try:
        conn.execute('BEGIN IMMEDIATE')
        if conn.execute('SELECT 1 FROM settings WHERE key=?', (marker,)).fetchone():
            conn.commit()
            return 0
        tasks = conn.execute("SELECT id FROM task_queue WHERE kind='vote' AND state='failed' "
                             "AND last_error='нет доступных рабочих прокси' AND substr(task_key,-10)=?",
                             (get_now().date().isoformat(),)).fetchall()
        for row in tasks:
            conn.execute("UPDATE task_queue SET state='deferred',next_attempt_at=?,updated_at=? WHERE id=?",
                         (now, now, row['id']))
        conn.execute('INSERT INTO audit_logs(user_id,action,details,created_at) VALUES (NULL,?,?,?)',
                     ('proxy_wait_recovery', json.dumps({'task_ids': [row['id'] for row in tasks]}), now))
        conn.execute('INSERT INTO settings(key,value) VALUES (?,?)', (marker, now))
        conn.commit()
        return len(tasks)
    except Exception:
        conn.rollback()
        raise


def begin_send(task_id):
    """Записать намерение до обращения к внешней форме."""
    from db.models import get_db, get_now
    conn = get_db()
    now = get_now()
    cursor = conn.execute("""
        UPDATE task_queue SET state='sending',updated_at=?
        WHERE id=? AND state IN ('running','sending') AND owner_pid=?
          AND (kind<>'vote' OR EXISTS (
              SELECT 1 FROM accounts a WHERE a.id=task_queue.target_id
              AND a.status='active' AND a.deleted_at IS NULL))
    """, (now.isoformat(), task_id, os.getpid()))
    conn.commit()
    if cursor.rowcount != 1:
        raise RuntimeError('Отправка отменена: задача уже занята или завершена')


def finish_task(task_id, state, error='', commit=True):
    """Зафиксировать итог задачи без экспоненциального backoff; считать только реальные failed."""
    import config
    from db.models import get_db, get_now
    conn = get_db()
    now = get_now()
    if state == 'failed':
        conn.execute("""
            UPDATE task_queue SET state=?,updated_at=?,next_attempt_at=NULL,last_error=?,
            finished_at=?,owner_pid=NULL,fail_attempts=COALESCE(fail_attempts,0)+1 WHERE id=?
        """, (state, now.isoformat(), error[:300], now.isoformat(), task_id))
        row = conn.execute('SELECT kind,target_id,fail_attempts FROM task_queue WHERE id=?', (task_id,)).fetchone()
        max_fails = int(getattr(config, 'MAX_DAILY_FAIL_ATTEMPTS', 20))
        if row and row['kind'] == 'vote' and int(row['fail_attempts'] or 0) >= max_fails:
            logger.warning(
                "Аккаунт №%s достиг порога ошибок (%s/%s) и переведён в суточный карантин — требует ручного разбора (%s)",
                row['target_id'], row['fail_attempts'], max_fails, error[:120],
            )
    else:
        conn.execute("""
            UPDATE task_queue SET state=?,updated_at=?,next_attempt_at=NULL,last_error=?,
            finished_at=?,owner_pid=NULL WHERE id=?
        """, (state, now.isoformat(), error[:300], now.isoformat(), task_id))
    if commit:
        conn.commit()


def recover_tasks():
    """Восстановить только задачи умерших владельцев, не трогая живой бот."""
    from utils.process_lock import task_owner_is_alive
    from db.models import get_db, get_now
    conn = get_db()
    now = get_now().isoformat()
    rows = conn.execute("SELECT * FROM task_queue WHERE state IN ('running','sending','uncertain')").fetchall()
    count = 0
    for row in rows:
        pid = row['owner_pid'] or 0
        if task_owner_is_alive(pid, row['started_at']):
            continue
        state = 'uncertain' if row['state'] in ('sending','uncertain') else 'pending'
        conn.execute("UPDATE task_queue SET state=?,owner_pid=NULL,updated_at=?,last_error=? WHERE id=?",
                     (state, now, 'Прервано перезапуском; отправка требует проверки' if state == 'uncertain' else '', row['id']))
        if state == 'uncertain' and row['kind'] == 'vote':
            payload = json.loads(row['payload'])
            # Голос мог уйти до падения: возвращаем его в очередь чтения истории.
            try:
                conn.execute("""
                    INSERT OR IGNORE INTO votes(account_id,server_id,nickname,voted_at,status,error,attempt_key)
                    VALUES (?,?,?,?,'uncertain',?,?)
                """, (row['target_id'], payload['server_id'], payload.get('nickname', ''), row['updated_at'],
                      'Отправка прервана; ожидается проверка истории', f"task:{row['id']}:{row['attempts']}"))
            except sqlite3.IntegrityError:
                # Аккаунт был удалён — голос не записываем, задачу всё равно восстанавливаем.
                logger.warning(f'Задача #{row["id"]}: аккаунт {row["target_id"]} не найден, голос не записан в votes')
        count += 1
    conn.commit()
    return count


def record_event(user_id, event):
    from db.models import get_db, get_now
    conn = get_db()
    conn.execute('INSERT OR IGNORE INTO product_events(user_id,event,created_at) VALUES (?,?,?)',
                 (user_id, event, get_now().isoformat()))
    conn.commit()
