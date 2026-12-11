"""
Database models for MMOVote
SQLite-based, simple and portable for both VPS and Termux
"""
import sqlite3
import threading
import logging
import re
import ipaddress
import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

import config

logger = logging.getLogger("mmovote.db")
_local = threading.local()


def _get_or_create_encryption_key() -> bytes:
    key = getattr(config, "DB_ENCRYPTION_KEY", "")
    if not key:
        from cryptography.fernet import Fernet
        key = Fernet.generate_key().decode()
        # Ключ можно применять только после успешного сохранения. Иначе после
        # перезапуска новые пароли окажутся безвозвратно зашифрованы другим ключом.
        env_path = Path(__file__).parent.parent / ".env"
        if not env_path.exists():
            raise RuntimeError(
                "DB_ENCRYPTION_KEY не задан, а файл .env отсутствует; "
                "автоматически сохранить новый ключ невозможно"
            )
        try:
            with open(env_path, "a", encoding="utf-8") as f:
                f.write(f"\nDB_ENCRYPTION_KEY={key}\n")
        except Exception as e:
            raise RuntimeError("Не удалось сохранить новый DB_ENCRYPTION_KEY в .env") from e
        config.DB_ENCRYPTION_KEY = key
        logger.info('Создан и сохранён новый DB_ENCRYPTION_KEY')
    return key.encode()


def encrypt_password(password: str) -> str:
    if not password:
        return ""
    try:
        from cryptography.fernet import Fernet
        key = _get_or_create_encryption_key()
        f = Fernet(key)
        return f.encrypt(password.encode()).decode()
    except Exception as e:
        logger.error(f'Не удалось зашифровать пароль: {e}')
        raise RuntimeError("Пароль не сохранён: ошибка шифрования") from e


def decrypt_password(encrypted_password: str) -> str:
    if not encrypted_password:
        return ""
    if not encrypted_password.startswith('gAAAA'):
        # Совместимость со старыми открытыми паролями до отдельной миграции.
        return encrypted_password
    try:
        from cryptography.fernet import Fernet
        key = _get_or_create_encryption_key()
        f = Fernet(key)
        return f.decrypt(encrypted_password.encode()).decode()
    except Exception as error:
        raise RuntimeError('Не удалось расшифровать пароль: проверьте сохранённый ключ шифрования') from error


def get_now() -> datetime:
    """Get current time in Moscow Standard Time (MSK) as a naive datetime object"""
    import pytz
    tz = pytz.timezone("Europe/Moscow")
    return datetime.now(tz).replace(tzinfo=None)


def validate_encryption_key():
    """Проверять сохранённый ключ до запуска задач, не изменяя .env."""
    row = get_db().execute("SELECT password FROM accounts WHERE password LIKE 'gAAAA%' LIMIT 1").fetchone()
    if not row:
        return
    if not config.DB_ENCRYPTION_KEY:
        raise RuntimeError('Ключ DB_ENCRYPTION_KEY отсутствует. Восстановите сохранённый ключ перед запуском бота.')
    try:
        from cryptography.fernet import Fernet
        Fernet(config.DB_ENCRYPTION_KEY.encode('ascii')).decrypt(row['password'].encode('ascii'))
    except Exception as error:
        raise RuntimeError('Сохранённый ключ не подходит к базе. Запуск задач отменён; восстановите прежний ключ.') from error



def get_db() -> sqlite3.Connection:
    """Thread-safe database connection"""
    if not hasattr(_local, "conn") or _local.conn is None:
        _local.conn = sqlite3.connect(config.DATABASE, timeout=30.0)
        _local.conn.row_factory = sqlite3.Row
        _local.conn.execute("PRAGMA journal_mode=WAL")
        _local.conn.execute("PRAGMA foreign_keys=ON")
    return _local.conn


def close_db():
    """Закрывает подключение текущего потока после фоновой работы."""
    connection = getattr(_local, "conn", None)
    if connection is not None:
        connection.close()
        _local.conn = None


def init_db(backup_before_migration: bool = False):
    """Create tables if they don't exist"""
    if backup_before_migration and Path(config.DATABASE).exists() and Path(config.DATABASE).stat().st_size:
        from contextlib import closing
        with closing(sqlite3.connect(Path(config.DATABASE).resolve().as_uri()+'?mode=ro', uri=True)) as old:
            try:
                migrated = old.execute('SELECT 1 FROM schema_version WHERE version=5').fetchone()
            except sqlite3.OperationalError:
                migrated = False
        if not migrated:
            from utils.maintenance import backup_database
            backup_database()
    conn = get_db()
    try:
        conn.execute("SELECT type FROM trial_abuse_prevention LIMIT 1")
    except sqlite3.OperationalError:
        try:
            conn.execute("DROP TABLE IF EXISTS trial_abuse_prevention")
            conn.commit()
        except:
            pass
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS accounts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT NOT NULL,
            password TEXT NOT NULL,
            nickname TEXT DEFAULT '',
            server_id TEXT NOT NULL DEFAULT '29150',
            proxy TEXT DEFAULT '',
            status TEXT NOT NULL DEFAULT 'active',
            votes_today INTEGER DEFAULT 0,
            votes_total INTEGER DEFAULT 0,
            last_vote TIMESTAMP,
            next_vote_allowed TIMESTAMP,
            cookies TEXT,
            owner_tg_id INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS votes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id INTEGER NOT NULL,
            server_id TEXT NOT NULL,
            nickname TEXT DEFAULT '',
            voted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            confirmed INTEGER DEFAULT 0,
            confirmed_at TIMESTAMP,
            screenshot_path TEXT,
            already_voted INTEGER DEFAULT 0,
            error TEXT,
            last_checked TIMESTAMP,
            status TEXT NOT NULL DEFAULT 'attempted',
            exit_ip TEXT DEFAULT '',
            check_count INTEGER DEFAULT 0,
            FOREIGN KEY (account_id) REFERENCES accounts(id)
        );

        CREATE TABLE IF NOT EXISTS users (
            tg_id INTEGER PRIMARY KEY,
            nickname TEXT DEFAULT '',
            is_admin INTEGER DEFAULT 0,
            registered_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS proxies (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            proxy TEXT NOT NULL UNIQUE,
            type TEXT DEFAULT 'http',
            status TEXT DEFAULT 'untested',
            last_checked TIMESTAMP,
            response_time_ms INTEGER DEFAULT 0,
            assigned_to INTEGER DEFAULT 0,
            last_used TIMESTAMP,
            reserved_until TIMESTAMP,
            avg_latency_ms REAL DEFAULT 1000,
            success_count INTEGER DEFAULT 0,
            fail_count INTEGER DEFAULT 0,
            last_latency_check TIMESTAMP,
            score REAL DEFAULT 0,
            jitter_ms REAL DEFAULT 0,
            exit_ip TEXT DEFAULT '',
            exit_subnet TEXT DEFAULT '',
            exit_ip_checked_at TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS proxy_ip_usage (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            exit_ip TEXT NOT NULL,
            exit_subnet TEXT DEFAULT '',
            proxy TEXT NOT NULL,
            used_at TIMESTAMP NOT NULL
        );

        CREATE TABLE IF NOT EXISTS vote_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id INTEGER,
            action TEXT NOT NULL,
            message TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT
        );

        CREATE TABLE IF NOT EXISTS audit_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            action TEXT NOT NULL,
            details TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE INDEX IF NOT EXISTS idx_accounts_owner ON accounts(owner_tg_id);
        CREATE INDEX IF NOT EXISTS idx_accounts_status ON accounts(status);
        CREATE INDEX IF NOT EXISTS idx_accounts_last_vote ON accounts(last_vote);
        CREATE INDEX IF NOT EXISTS idx_votes_account_id ON votes(account_id);
        CREATE INDEX IF NOT EXISTS idx_votes_voted_at ON votes(voted_at);
        CREATE INDEX IF NOT EXISTS idx_votes_confirmed ON votes(confirmed);
        CREATE INDEX IF NOT EXISTS idx_proxies_status ON proxies(status);

        -- Phase 3.1 composite indexes
        CREATE INDEX IF NOT EXISTS idx_accounts_status_lastvote ON accounts(status, last_vote);
        CREATE INDEX IF NOT EXISTS idx_audit_logs_user_created ON audit_logs(user_id, created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_votes_confirmed_voted ON votes(confirmed, voted_at);

        CREATE TABLE IF NOT EXISTS trial_abuse_prevention (
            type TEXT NOT NULL,
            value TEXT NOT NULL,
            first_tg_id INTEGER NOT NULL,
            registered_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (type, value)
        );

        CREATE TABLE IF NOT EXISTS promo_nicks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            nick TEXT NOT NULL UNIQUE,
            owner_tg_id INTEGER NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS promo_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            nick TEXT NOT NULL,
            nick_id INTEGER DEFAULT 0,
            owner_tg_id INTEGER DEFAULT 0,
            tab_index INTEGER NOT NULL,
            promo TEXT NOT NULL,
            link TEXT DEFAULT '',
            status TEXT NOT NULL DEFAULT 'pending',
            error TEXT,
            sent_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE INDEX IF NOT EXISTS idx_promo_nicks_owner ON promo_nicks(owner_tg_id);
        CREATE INDEX IF NOT EXISTS idx_promo_history_nick ON promo_history(nick);
    """)
    conn.commit()

    # Migration: Add columns to users table
    for col, definition in [
        ("trial_until", "TIMESTAMP"),
        ("subscription_until", "TIMESTAMP"),
        ("plan", "TEXT NOT NULL DEFAULT 'trial'"),
        ("status", "TEXT NOT NULL DEFAULT 'active'"),
        ("account_limit", "INTEGER DEFAULT 3")
    ]:
        try:
            conn.execute(f"ALTER TABLE users ADD COLUMN {col} {definition}")
            conn.commit()
        except sqlite3.OperationalError:
            pass

    # Migration: Add last_used column if it does not exist
    try:
        conn.execute("ALTER TABLE proxies ADD COLUMN last_used TIMESTAMP")
        conn.commit()
    except sqlite3.OperationalError:
        pass

    # Phase 2.1 - Soft-delete support for accounts (deleted_at timestamp)
    try:
        conn.execute("ALTER TABLE accounts ADD COLUMN deleted_at TIMESTAMP")
        conn.commit()
    except sqlite3.OperationalError:
        pass

    # Индивидуальный кулдаун конкретного аккаунта по явному ответу сайта
    try:
        conn.execute("ALTER TABLE accounts ADD COLUMN next_vote_allowed TIMESTAMP")
        conn.commit()
    except sqlite3.OperationalError:
        pass

    # Phase 2.3 - admin_id on audit_logs (track which admin made a change)
    try:
        conn.execute("ALTER TABLE audit_logs ADD COLUMN admin_id INTEGER")
        conn.commit()
    except sqlite3.OperationalError:
        pass

    # Phase 2.7 - Idempotent migration tracking table.
    # version=1 is the initial schema state after the above ALTERs.
    # Future migrations should INSERT a new version row inside their try/except.
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS schema_version (
                version INTEGER PRIMARY KEY,
                applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("INSERT OR IGNORE INTO schema_version (version) VALUES (1)")
        conn.commit()
    except Exception as e:
        logger.warning(f'Не удалось записать версию схемы: {e}')

    # Migration: Add scoring columns to proxies table
    for col, definition in [
        ("avg_latency_ms", "REAL DEFAULT 1000"),
        ("success_count", "INTEGER DEFAULT 0"),
        ("fail_count", "INTEGER DEFAULT 0"),
        ("last_latency_check", "TIMESTAMP"),
        ("score", "REAL DEFAULT 0"),
        ("jitter_ms", "REAL DEFAULT 0"),
        ("reserved_until", "TIMESTAMP"),
        ("exit_ip", "TEXT DEFAULT ''"),
        ("exit_subnet", "TEXT DEFAULT ''"),
        ("exit_ip_checked_at", "TIMESTAMP")
    ]:
        try:
            conn.execute(f"ALTER TABLE proxies ADD COLUMN {col} {definition}")
            conn.commit()
        except sqlite3.OperationalError:
            pass

    # Migration: separate "already voted today" from real failed attempts.
    try:
        conn.execute("ALTER TABLE votes ADD COLUMN already_voted INTEGER DEFAULT 0")
        conn.commit()
    except sqlite3.OperationalError:
        pass

    try:
        conn.execute("ALTER TABLE votes ADD COLUMN last_checked TIMESTAMP")
        conn.commit()
    except sqlite3.OperationalError:
        pass

    for col, definition in [
        ("status", "TEXT NOT NULL DEFAULT 'attempted'"),
        ("exit_ip", "TEXT DEFAULT ''"),
        ("check_count", "INTEGER DEFAULT 0"),
        ("proxy", "TEXT DEFAULT ''"),
    ]:
        try:
            conn.execute(f"ALTER TABLE votes ADD COLUMN {col} {definition}")
            conn.commit()
        except sqlite3.OperationalError:
            pass

    # Восстановить смысл статусов только при первом переходе на схему №2.
    # Повторный запуск не должен возвращать rejected/uncertain обратно в attempted.
    schema_v2_exists = conn.execute(
        "SELECT 1 FROM schema_version WHERE version=2"
    ).fetchone()
    if not schema_v2_exists:
        conn.execute("""
            UPDATE votes
            SET status = CASE
                WHEN confirmed = 1 THEN 'confirmed'
                WHEN IFNULL(already_voted, 0) = 1 THEN 'already_voted'
                WHEN error IS NULL OR error = '' THEN 'submitted'
                ELSE 'attempted'
            END
        """)
        conn.commit()

    # Индексы по мигрируемым колонкам создаются только после ALTER TABLE.
    # Иначе запуск на старой БД падает с "no such column: score".
    try:
        conn.executescript("""
            CREATE INDEX IF NOT EXISTS idx_proxies_status_score
                ON proxies(status, score DESC);
            CREATE INDEX IF NOT EXISTS idx_proxies_exit_ip
                ON proxies(exit_ip);
            CREATE INDEX IF NOT EXISTS idx_proxy_ip_usage_ip_used
                ON proxy_ip_usage(exit_ip, used_at);
            CREATE INDEX IF NOT EXISTS idx_proxy_ip_usage_subnet_used
                ON proxy_ip_usage(exit_subnet, used_at);
            CREATE INDEX IF NOT EXISTS idx_votes_status_voted
                ON votes(status, voted_at);

            CREATE TRIGGER IF NOT EXISTS prevent_duplicate_active_account_email
            BEFORE INSERT ON accounts
            WHEN EXISTS (
                SELECT 1 FROM accounts
                WHERE lower(email) = lower(NEW.email)
                  AND status != 'deleted'
                  AND deleted_at IS NULL
            )
            BEGIN
                SELECT RAISE(ABORT, 'duplicate account email');
            END;
        """)
        conn.commit()
    except sqlite3.OperationalError as e:
        logger.warning(f'Не удалось создать миграционные индексы/ограничения: {e}')

    try:
        conn.execute("INSERT OR IGNORE INTO schema_version (version) VALUES (2)")
        conn.commit()
    except Exception as e:
        logger.warning(f'Не удалось записать версию схемы 2: {e}')

    for col, definition in [
        ("nick_id", "INTEGER DEFAULT 0"),
        ("owner_tg_id", "INTEGER DEFAULT 0"),
    ]:
        try:
            conn.execute(f"ALTER TABLE promo_history ADD COLUMN {col} {definition}")
            conn.commit()
        except sqlite3.OperationalError:
            pass
    try:
        conn.execute("CREATE INDEX IF NOT EXISTS idx_promo_history_owner_sent ON promo_history(owner_tg_id, sent_at)")
        conn.commit()
    except sqlite3.OperationalError:
        pass

    from db.runtime import migrate_runtime
    migrate_runtime(conn)

    # Seed users table from accounts table (for backward compatibility)
    try:
        conn.execute("""
            INSERT OR IGNORE INTO users (tg_id, nickname, trial_until, plan)
            SELECT DISTINCT owner_tg_id, 'User_' || owner_tg_id, ?, 'trial'
            FROM accounts WHERE owner_tg_id > 0
        """, ((get_now() + timedelta(days=7)).isoformat(),))
        conn.commit()
    except Exception as e:
        logger.warning(f'Не удалось восстановить пользователей по аккаунтам: {e}')


# ─── Account Operations ───

def add_account(email: str, password: str, nickname: str = "",
                server_id: str = "", proxy: str = "",
                owner_tg_id: int = 0) -> int:
    # Phase 2.4 - validate nickname: strip, length-limit, strip markdown/control chars
    nickname = (nickname or "").strip()[:64]
    nickname = re.sub(r'[\x00-\x1f*_`\[\]\\]', '', nickname)

    email = (email or "").strip().lower()
    if not email:
        raise ValueError("Email аккаунта не может быть пустым")

    conn = get_db()
    duplicate = conn.execute(
        """
        SELECT id FROM accounts
        WHERE lower(email)=lower(?)
          AND status != 'deleted'
          AND deleted_at IS NULL
        LIMIT 1
        """,
        (email,),
    ).fetchone()
    if duplicate:
        raise ValueError("Этот MMOTOP-аккаунт уже добавлен в бота")

    encrypted_password = encrypt_password(password)
    try:
        c = conn.execute(
            "INSERT INTO accounts (email, password, nickname, server_id, proxy, owner_tg_id) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (email, encrypted_password, nickname, server_id or config.SERVER_ID, proxy, owner_tg_id)
        )
    except sqlite3.IntegrityError as e:
        if "duplicate account email" in str(e).lower():
            raise ValueError("Этот MMOTOP-аккаунт уже добавлен в бота") from e
        raise
    conn.commit()
    account_id = c.lastrowid
    # Phase 2.3 - audit log for account creation
    try:
        add_audit_log(owner_tg_id, "account_added", f"account_id={account_id}, email={email}")
    except Exception:
        pass
    from db.runtime import record_event
    if owner_tg_id:
        record_event(owner_tg_id, "account_added")
    return account_id


def get_account(account_id: int) -> Optional[dict]:
    # Phase 2.1 - exclude soft-deleted accounts
    conn = get_db()
    row = conn.execute(
        "SELECT * FROM accounts WHERE id=? AND status != 'deleted' AND deleted_at IS NULL",
        (account_id,),
    ).fetchone()
    if row:
        acc = dict(row)
        acc["password"] = decrypt_password(acc["password"])
        return acc
    return None


def get_all_accounts(status: str = "") -> list[dict]:
    # Phase 2.1 - by default exclude soft-deleted accounts; pass status='deleted'
    # explicitly if you want to inspect them.
    conn = get_db()
    if status:
        rows = conn.execute(
            "SELECT * FROM accounts WHERE status=? ORDER BY id", (status,)
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM accounts WHERE deleted_at IS NULL "
            "AND LOWER(COALESCE(status, '')) NOT IN ('deleted', 'archived', 'archive') ORDER BY id"
        ).fetchall()

    result = []
    for r in rows:
        acc = dict(r)
        acc["password"] = decrypt_password(acc["password"])
        result.append(acc)
    return result


def get_user_accounts(owner_tg_id: int) -> list[dict]:
    """Get accounts belonging to a specific Telegram user, with passwords decrypted"""
    conn = get_db()
    rows = conn.execute(
        "SELECT * FROM accounts WHERE owner_tg_id=? AND status != 'deleted' AND deleted_at IS NULL ORDER BY id",
        (owner_tg_id,)
    ).fetchall()
    result = []
    for r in rows:
        acc = dict(r)
        acc["password"] = decrypt_password(acc["password"])
        result.append(acc)
    return result



def get_active_accounts(ignore_backoff: bool = False) -> list[dict]:
    """Get accounts that are ready to vote today and belong to active subscribers/trials or bot admins."""
    # Phase 2.1 - exclude soft-deleted accounts; the INNER JOIN with users also
    # acts as a de-facto orphan check for accounts.owner_tg_id.
    conn = get_db()
    today = get_now().strftime("%Y-%m-%d")
    now_str = get_now().isoformat()
    import config
    admin_ids = getattr(config, "ADMIN_IDS", [])
    admin_clause = ""
    params = []
    if admin_ids:
        placeholders = ",".join("?" for _ in admin_ids)
        admin_clause = f"u.tg_id IN ({placeholders}) OR "
        params.extend(admin_ids)
    params.extend([now_str, now_str, now_str, str(config.SERVER_ID), today,
                   str(config.SERVER_ID), today, str(config.SERVER_ID), today])
    quarantine_clause = ""
    if not ignore_backoff:
        max_fails = int(getattr(config, "MAX_DAILY_FAIL_ATTEMPTS", 20))
        quarantine_clause = """
        AND NOT EXISTS (
            SELECT 1 FROM task_queue t
            WHERE t.task_key='vote:'||a.id||':'||COALESCE(NULLIF(a.server_id,''), ?)||':'||?
              AND t.kind='vote'
              AND t.state='failed'
              AND COALESCE(t.fail_attempts, 0) >= ?
        )"""
        params.extend([str(config.SERVER_ID), today, max_fails])

    query = f"""
        SELECT a.* FROM accounts a
        JOIN users u ON a.owner_tg_id = u.tg_id
        WHERE a.status = 'active'
        AND a.deleted_at IS NULL
        AND u.status = 'active'
        AND (
            {admin_clause}
            datetime(u.trial_until) >= datetime(?)
            OR datetime(u.subscription_until) >= datetime(?)
        )
        AND (a.next_vote_allowed IS NULL OR datetime(a.next_vote_allowed) <= datetime(?))
        AND NOT EXISTS (
            SELECT 1 FROM vote_confirmations c
            WHERE c.account_id=a.id
              AND c.server_id=COALESCE(NULLIF(a.server_id,''), ?)
              AND c.vote_day=?
        )
        AND NOT EXISTS (
            SELECT 1 FROM votes v WHERE v.account_id=a.id
            AND v.server_id=COALESCE(NULLIF(a.server_id,''), ?)
            AND substr(v.voted_at,1,10)=?
            AND (v.confirmed=1 OR v.status IN ('submitted','uncertain'))
        )
        AND NOT EXISTS (
            SELECT 1 FROM task_queue t WHERE t.target_id=a.id AND t.kind='vote'
            AND (
                t.state IN ('running','sending')
                OR (
                    t.task_key='vote:'||a.id||':'||COALESCE(NULLIF(a.server_id,''), ?)||':'||?
                    AND t.state IN ('awaiting_confirm','uncertain')
                )
            )
        ){quarantine_clause}
        ORDER BY CASE WHEN a.last_vote IS NULL THEN 0 ELSE 1 END, a.last_vote ASC
    """
    rows = conn.execute(query, tuple(params)).fetchall()

    result = []
    for r in rows:
        acc = dict(r)
        acc["password"] = decrypt_password(acc["password"])
        result.append(acc)
    return result


def vote_block_reason(account_id, server_id):
    """Блокировка при подтверждении, ожидании сверки за день, активном кулдауне или текущей отправке."""
    conn = get_db()
    now = get_now()
    day = now.date().isoformat()
    if conn.execute(
        'SELECT 1 FROM vote_confirmations WHERE account_id=? AND server_id=? AND vote_day=?',
        (account_id, server_id, day)
    ).fetchone():
        return 'confirmed'
    if conn.execute(
        'SELECT 1 FROM votes WHERE account_id=? AND server_id=? AND confirmed=1 AND substr(voted_at,1,10)=?',
        (account_id, server_id, day)
    ).fetchone():
        return 'confirmed'
    if conn.execute(
        "SELECT 1 FROM votes WHERE account_id=? AND server_id=? AND substr(voted_at,1,10)=? "
        "AND status IN ('submitted','uncertain')",
        (account_id, server_id, day)
    ).fetchone():
        return 'awaiting_confirm'
    acc = conn.execute('SELECT next_vote_allowed FROM accounts WHERE id=?', (account_id,)).fetchone()
    if acc and acc['next_vote_allowed']:
        try:
            if datetime.fromisoformat(str(acc['next_vote_allowed']).replace(' ', 'T')) > now:
                return 'cooldown'
        except ValueError:
            pass
    if conn.execute(
        "SELECT 1 FROM task_queue WHERE target_id=? AND kind='vote' AND state IN ('running','sending')",
        (account_id,),
    ).fetchone():
        return 'running'
    day_task = conn.execute(
        "SELECT state FROM task_queue WHERE task_key=?",
        (f"vote:{account_id}:{server_id}:{day}",),
    ).fetchone()
    if day_task and day_task['state'] in ('awaiting_confirm', 'uncertain'):
        return 'awaiting_confirm'
    return ''


def update_account_status(account_id: int, status: str, votes_today: int = 0):
    conn = get_db()
    conn.execute(
        "UPDATE accounts SET status=?, votes_today=? WHERE id=?",
        (status, votes_today, account_id)
    )
    conn.commit()


def _account_status_after_failed_vote(error: str = "") -> str:
    from utils.account_errors import account_error_status
    return account_error_status(error) or 'active'


def account_vote_unavailable(account_id: int) -> str:
    """Проверить состояние непосредственно в БД, а не в старом снимке очереди."""
    row = get_db().execute("""
        SELECT a.status,a.deleted_at,a.owner_tg_id,u.tg_id,u.status AS user_status,
               u.is_admin,u.trial_until,u.subscription_until
        FROM accounts a LEFT JOIN users u ON u.tg_id=a.owner_tg_id WHERE a.id=?
    """, (account_id,)).fetchone()
    if not row or row['deleted_at'] or row['status'] == 'deleted':
        return 'Аккаунт удалён'
    if row['status'] != 'active':
        return 'Аккаунт приостановлен; проверьте его состояние'
    if row['tg_id'] is None or row['user_status'] != 'active':
        return 'Владелец отсутствует или заблокирован'
    if row['is_admin'] or row['owner_tg_id'] in config.ADMIN_IDS:
        return ''
    now = get_now().isoformat()
    if not any(value and value.replace(' ', 'T') >= now for value in (row['trial_until'], row['subscription_until'])):
        return 'Нет активной подписки'
    return ''


def update_account_after_vote(account_id: int, success: bool, error: str = "", proxy: str = ""):
    conn = get_db()
    now = get_now().isoformat()
    if success:
        if proxy:
            conn.execute("""
                UPDATE accounts 
                SET last_vote=?, votes_today=votes_today+1, votes_total=votes_total+1, status='active', proxy=?
                WHERE id=?
            """, (now, proxy, account_id))
        else:
            conn.execute("""
                UPDATE accounts 
                SET last_vote=?, votes_today=votes_today+1, votes_total=votes_total+1, status='active'
                WHERE id=?
            """, (now, account_id))
    else:
        status_to_set = _account_status_after_failed_vote(error)

        conn.execute("""
            UPDATE accounts 
            SET status=? WHERE id=?
        """, (status_to_set, account_id))
        if error:
            add_log(account_id, "vote_error", error[:200])
    conn.commit()


def reset_all_account_statuses():
    """Reset status of error accounts to 'active' and clear cooldown/failed tasks so they can retry."""
    conn = get_db()
    now_iso = get_now().isoformat()
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("""
            UPDATE accounts
            SET status='active', last_vote=NULL, next_vote_allowed=NULL, votes_today=0
            WHERE status='error' AND deleted_at IS NULL
        """)
        conn.execute("""
            UPDATE task_queue
            SET state='cancelled', owner_pid=NULL, next_attempt_at=NULL, attempts=0, fail_attempts=0,
                updated_at=?, finished_at=?, last_error='Сброс ошибок администратором'
            WHERE kind='vote' AND state IN ('failed', 'deferred')
        """, (now_iso, now_iso))
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def delete_account(account_id: int):
    """Soft-delete an account: keep the row + its votes for audit, mark as 'deleted'."""
    conn = get_db()
    # Look up the owner so we can write a meaningful audit log entry
    owner_row = conn.execute(
        "SELECT owner_tg_id FROM accounts WHERE id=?", (account_id,)
    ).fetchone()
    owner_tg_id = owner_row["owner_tg_id"] if owner_row else 0

    conn.execute(
        "UPDATE accounts SET status='deleted', deleted_at=? WHERE id=?",
        (get_now().isoformat(), account_id),
    )
    conn.execute("UPDATE task_queue SET state='cancelled',owner_pid=NULL,next_attempt_at=NULL,"
                 "updated_at=?,finished_at=?,last_error='Аккаунт удалён' "
                 "WHERE kind='vote' AND target_id=? AND state IN ('pending','failed','deferred','running')",
                 (get_now().isoformat(), get_now().isoformat(), account_id))
    conn.commit()
    # Phase 2.3 - audit the deletion (votes are intentionally NOT removed;
    # FK is preserved so historical stats/audit trail remain intact)
    try:
        add_audit_log(owner_tg_id, "account_deleted", f"account_id={account_id}")
    except Exception:
        pass


# ─── Vote Operations ───

def add_vote(account_id: int, server_id: str, nickname: str,
             screenshot_path: str = "", error: str = "",
             already_voted: bool = False, status: str = "",
             exit_ip: str = "") -> int:
    conn = get_db()
    if not status:
        if already_voted:
            status = "already_voted"
        elif error:
            status = "attempted"
        else:
            status = "submitted"
    c = conn.execute(
        "INSERT INTO votes (account_id, server_id, nickname, voted_at, screenshot_path, already_voted, error, status, exit_ip) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            account_id,
            server_id,
            nickname,
            get_now().isoformat(),
            screenshot_path,
            1 if already_voted else 0,
            error,
            status,
            (exit_ip or "").strip(),
        )
    )
    conn.commit()
    return c.lastrowid


def mark_account_already_voted(account_id: int, proxy: str = ""):
    """Mark account as processed for today without increasing vote counters."""
    conn = get_db()
    now = get_now().isoformat()
    if proxy:
        conn.execute(
            "UPDATE accounts SET last_vote=?, status='active', proxy=? WHERE id=?",
            (now, proxy, account_id),
        )
    else:
        conn.execute(
            "UPDATE accounts SET last_vote=?, status='active' WHERE id=?",
            (now, account_id),
        )
    conn.commit()


def save_vote_result(account: dict, result: dict,
                     server_id: str = "", nickname: str = "") -> int:
    """Persist VoteEngine result consistently for scheduled, manual, and CLI runs."""
    actual_server_id = str(server_id or account.get("server_id") or config.SERVER_ID)
    actual_nickname = nickname if nickname != "" else account.get("nickname", "")
    already_voted = bool(result.get("already_voted"))
    success = bool(result.get("success"))
    error = "" if success else result.get("error", "")

    if success and already_voted:
        vote_status = "already_voted"
    elif success:
        vote_status = "submitted"
    elif result.get("uncertain"):
        vote_status = "uncertain"
    elif result.get('deferred'):
        vote_status = 'deferred'
    else:
        vote_status = "attempted"

    conn = get_db()
    now = get_now().isoformat()
    proxy = result.get("proxy", "")
    exit_ip = (result.get("exit_ip") or "").strip()
    try:
        conn.execute("BEGIN IMMEDIATE")
        # Подтверждение может вернуться после полуночи. Голос относится ко дню начала отправки.
        voted_at = now
        if result.get('task_id'):
            sending = conn.execute("SELECT updated_at FROM task_queue WHERE id=? AND kind='vote' AND state='sending'",
                                   (result['task_id'],)).fetchone()
            if sending:
                voted_at = sending['updated_at']
        if result.get('attempt_key'):
            existing = conn.execute('SELECT id FROM votes WHERE attempt_key=?', (result['attempt_key'],)).fetchone()
            if existing:
                conn.commit()
                result['vote_id'] = existing['id']
                return existing['id']
        cursor = conn.execute(
            """
            INSERT INTO votes (
                account_id, server_id, nickname, voted_at, screenshot_path,
                already_voted, error, status, exit_ip, attempt_key, proxy
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                account["id"], actual_server_id, actual_nickname, voted_at,
                result.get("screenshot", ""), 1 if already_voted else 0,
                error, vote_status, exit_ip, result.get('attempt_key'),
                proxy,
            ),
        )
        vote_id = cursor.lastrowid

        if success and already_voted:
            if proxy:
                conn.execute(
                    "UPDATE accounts SET last_vote=?, proxy=? WHERE id=? AND deleted_at IS NULL AND status<>'deleted'",
                    (voted_at, proxy, account["id"]),
                )
            else:
                conn.execute(
                    "UPDATE accounts SET last_vote=? WHERE id=? AND deleted_at IS NULL AND status<>'deleted'",
                    (voted_at, account["id"]),
                )
        elif success:
            if proxy:
                conn.execute(
                    """
                    UPDATE accounts
                    SET last_vote=?, proxy=?
                    WHERE id=? AND deleted_at IS NULL AND status<>'deleted'
                    """,
                    (voted_at, proxy, account["id"]),
                )
            else:
                conn.execute(
                    """
                    UPDATE accounts
                    SET last_vote=?
                    WHERE id=? AND deleted_at IS NULL AND status<>'deleted'
                    """,
                    (voted_at, account["id"]),
                )
        else:
            account_status = _account_status_after_failed_vote(error)
            conn.execute(
                "UPDATE accounts SET status=? WHERE id=? AND status='active' AND deleted_at IS NULL",
                (account_status, account["id"]),
            )
            if error:
                conn.execute(
                    "INSERT INTO vote_log (account_id, action, message) VALUES (?, ?, ?)",
                    (account["id"], 'vote_deferred' if result.get('deferred') else 'vote_error', error[:200]),
                )

        # Индивидуальный кулдаун обновляется только при явном сообщении сайта об ожидании.
        next_vote_allowed = result.get("next_vote_allowed")
        if next_vote_allowed:
            conn.execute(
                "UPDATE accounts SET next_vote_allowed=? WHERE id=? AND deleted_at IS NULL AND status<>'deleted'",
                (next_vote_allowed, account["id"]),
            )

        if result.get('task_id'):
            from db.runtime import finish_task
            finish_task(result['task_id'], result['task_state'], error, commit=False)
        conn.commit()
    except Exception:
        conn.rollback()
        raise

    result["vote_id"] = vote_id
    result["account_email"] = account.get("email", "")
    return vote_id


def confirm_vote(vote_id: int, history_row: Optional[dict] = None) -> bool:
    """Один аккаунт/сервер/день получает одно устойчивое подтверждение."""
    from utils.mmotop_history import history_key, history_row_is_accepted
    if history_row is not None and not history_row_is_accepted(history_row):
        return False
    conn = get_db()
    now = get_now().isoformat()
    try:
        conn.execute('BEGIN IMMEDIATE')
        vote = conn.execute('SELECT * FROM votes WHERE id=?', (vote_id,)).fetchone()
        if not vote or vote['confirmed']:
            conn.commit()
            return False
        if history_row is not None:
            from utils.mmotop_history import match_votes_to_history
            if not match_votes_to_history([dict(vote)], [history_row]):
                conn.commit()
                return False
        day = vote['voted_at'][:10]
        key = history_key(vote['account_id'], vote['server_id'], history_row) if history_row else ''
        previous = conn.execute("""
            SELECT vote_id FROM vote_confirmations WHERE
            (account_id=? AND server_id=? AND vote_day=?) OR (history_key=? AND history_key<>'')
        """, (vote['account_id'], vote['server_id'], day, key)).fetchone()
        if previous:
            conn.execute("UPDATE votes SET status='duplicate',duplicate_of=?,last_checked=? WHERE id=?",
                         (previous['vote_id'], now, vote_id))
            conn.execute("UPDATE task_queue SET state='completed',owner_pid=NULL,updated_at=? WHERE task_key=?",
                         (now, f"vote:{vote['account_id']}:{vote['server_id']}:{day}"))
            conn.commit()
            return False
        conn.execute("""
            INSERT INTO vote_confirmations(account_id,server_id,vote_day,vote_id,history_key,confirmed_at)
            VALUES (?,?,?,?,?,?)
        """, (vote['account_id'], vote['server_id'], day, vote_id, key, now))
        conn.execute("""
            UPDATE votes SET confirmed=1,confirmed_at=?,error='',check_error='',last_checked=?,history_key=?,
            status=CASE WHEN already_voted=1 THEN 'already_voted' ELSE 'confirmed' END WHERE id=?
        """, (now, now, key, vote_id))
        if not vote['already_voted']:
            conn.execute('UPDATE accounts SET votes_total=votes_total+1, '
                         'votes_today=votes_today+?,last_vote=CASE WHEN last_vote IS NULL OR last_vote<? THEN ? ELSE last_vote END WHERE id=?',
                         (int(day == get_now().date().isoformat()), vote['voted_at'], vote['voted_at'], vote['account_id']))
        from db.runtime import finish_task
        task = conn.execute('SELECT id FROM task_queue WHERE task_key=?',
                            (f"vote:{vote['account_id']}:{vote['server_id']}:{day}",)).fetchone()
        if task:
            finish_task(task['id'], 'completed', commit=False)
        conn.execute("INSERT INTO settings(key,value) VALUES ('last_confirmed_vote_at',?) "
                     "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (now,))
        conn.commit()
        from db.runtime import record_event
        owner = conn.execute('SELECT owner_tg_id FROM accounts WHERE id=?', (vote['account_id'],)).fetchone()
        if owner and owner['owner_tg_id']:
            record_event(owner['owner_tg_id'], 'first_vote_confirmed')
        return True
    except Exception:
        conn.rollback()
        raise


def get_unconfirmed_votes(interval_hours: int = 3, min_age_hours: int = 3) -> list[dict]:
    """Вернуть отправки не раньше чем через 3 часа для сверки `/users/votes`."""
    conn = get_db()
    now = get_now()
    cutoff = (now - timedelta(hours=min_age_hours)).isoformat()
    check_cutoff = (now - timedelta(hours=interval_hours)).isoformat()
    from services.vote_timing import HISTORY_TECHNICAL_RETRY_MINUTES
    technical_cutoff = (now - timedelta(minutes=HISTORY_TECHNICAL_RETRY_MINUTES)).isoformat()
    rows = conn.execute("""
        SELECT v.*, a.email, a.password, a.owner_tg_id
        FROM votes v JOIN accounts a ON v.account_id = a.id
        WHERE v.confirmed = 0
          AND a.status='active' AND a.deleted_at IS NULL
          AND IFNULL(v.already_voted, 0) = 0
          AND v.status IN ('submitted', 'uncertain')
          AND v.voted_at <= ?
          AND (v.last_checked IS NULL OR v.last_checked <=
               CASE WHEN v.check_error<>'' THEN ? ELSE ? END)
        ORDER BY v.voted_at
    """, (cutoff, technical_cutoff, check_cutoff)).fetchall()
        
    result = []
    for r in rows:
        vote = dict(r)
        vote["password"] = decrypt_password(vote["password"])
        result.append(vote)
    return result


def mark_vote_not_found(vote_id: int, reject_after_hours: Optional[int] = None,
                        minimum_checks: int = 3) -> bool:
    """Отметить проверку; после длительного ожидания перевести голос в rejected."""
    if reject_after_hours is None:
        reject_after_hours = int(getattr(config, "VOTE_REJECT_AFTER_HOURS", 36))
    conn = get_db()
    row = conn.execute(
        "SELECT account_id,server_id,voted_at,status,confirmed,IFNULL(check_count, 0) AS check_count FROM votes WHERE id=?",
        (vote_id,),
    ).fetchone()
    if not row or row['confirmed'] or row['status'] not in ('submitted','uncertain'):
        return False

    try:
        voted_at = datetime.fromisoformat(str(row["voted_at"]).replace(" ", "T"))
        age = get_now() - voted_at
    except (TypeError, ValueError):
        age = timedelta(0)
    new_count = int(row["check_count"] or 0) + 1
    rejected = age >= timedelta(hours=reject_after_hours) and new_count >= minimum_checks
    if rejected:
        conn.execute(
            """
            UPDATE votes
            SET last_checked=?, check_count=?, check_error='', status='rejected', confirmed=0,
                error='Голос не найден в истории MMOTOP после нескольких проверок'
            WHERE id=?
            """,
            (get_now().isoformat(), new_count, vote_id),
        )
        from db.runtime import finish_task
        task = conn.execute('SELECT id FROM task_queue WHERE task_key=?',
                            (f"vote:{row['account_id']}:{row['server_id']}:{row['voted_at'][:10]}",)).fetchone()
        if task:
            finish_task(task['id'], 'failed', 'Голос не найден после отложенных проверок', commit=False)
    else:
        conn.execute(
            "UPDATE votes SET last_checked=?, check_count=?,check_error='' WHERE id=?",
            (get_now().isoformat(), new_count, vote_id),
        )
    conn.commit()
    return rejected


def defer_vote_check(vote_id: int, reason: str = ''):
    """Отложить проверку из-за технической ошибки, не считая это отсутствием голоса."""
    conn = get_db()
    conn.execute(
        "UPDATE votes SET last_checked=?,check_error=? WHERE id=? AND confirmed=0",
        (get_now().isoformat(), reason[:240], vote_id),
    )
    conn.commit()


def is_vote_confirmed_today(account_id: int) -> bool:
    """Check if the account already has a confirmed or already_voted vote for today"""
    conn = get_db()
    today = get_now().strftime("%Y-%m-%d")
    row = conn.execute("""
        SELECT COUNT(*) as c FROM votes 
        WHERE account_id = ? 
        AND date(voted_at) = ? 
        AND (confirmed = 1 OR IFNULL(already_voted, 0) = 1)
    """, (account_id, today)).fetchone()
    return (row["c"] > 0) if row else False


def get_today_stats() -> dict:
    conn = get_db()
    today = get_now().strftime("%Y-%m-%d")
    
    total = conn.execute(
        "SELECT COUNT(*) as c FROM accounts WHERE deleted_at IS NULL "
        "AND LOWER(COALESCE(status, '')) NOT IN ('deleted', 'archived', 'archive')"
    ).fetchone()["c"]
    active = conn.execute(
        "SELECT COUNT(*) as c FROM accounts WHERE status='active' AND deleted_at IS NULL"
    ).fetchone()["c"]
    attempts_today = conn.execute(
        "SELECT COUNT(*) as c FROM votes WHERE date(voted_at)=?", (today,)
    ).fetchone()["c"]
    votes_today = conn.execute(
        "SELECT COUNT(DISTINCT CAST(account_id AS TEXT)||':'||server_id) as c FROM votes WHERE date(voted_at)=? "
        "AND IFNULL(already_voted, 0)=0 AND status IN ('submitted','confirmed') AND (error IS NULL OR error='')",
        (today,)
    ).fetchone()["c"]
    confirmed = conn.execute(
        "SELECT COUNT(*) as c FROM vote_confirmations WHERE vote_day=?", (today,)
    ).fetchone()["c"]
    errors = conn.execute(
        "SELECT COUNT(*) as c FROM votes WHERE date(voted_at)=? "
        "AND IFNULL(already_voted, 0)=0 AND status IN ('attempted','rejected') "
        "AND error IS NOT NULL AND error != '' AND error<>'нет доступных рабочих прокси'",
        (today,)
    ).fetchone()["c"]
    deferred = conn.execute("SELECT COUNT(*) FROM votes WHERE date(voted_at)=? AND "
                            "(status='deferred' OR (status='attempted' AND error='нет доступных рабочих прокси'))",
                            (today,)).fetchone()[0]
    already_voted = conn.execute(
        "SELECT COUNT(*) as c FROM votes WHERE date(voted_at)=? AND IFNULL(already_voted, 0)=1",
        (today,),
    ).fetchone()["c"]
    
    return {
        "total": total,
        "active": active,
        "attempts_today": attempts_today,
        "votes_today": votes_today,
        "confirmed": confirmed,
        "errors": errors,
        "deferred": deferred,
        "already_voted": already_voted,
    }


def get_weekly_report() -> list[dict]:
    conn = get_db()
    rows = conn.execute("""
        SELECT date(voted_at) as day,
               COUNT(*) as attempts,
               COUNT(DISTINCT CASE WHEN IFNULL(already_voted, 0)=0 AND (error IS NULL OR error='') THEN CAST(account_id AS TEXT)||':'||server_id END) as votes,
               COUNT(DISTINCT CASE WHEN confirmed=1 THEN CAST(account_id AS TEXT)||':'||server_id END) as confirmed,
               SUM(CASE WHEN IFNULL(already_voted, 0)=1 THEN 1 ELSE 0 END) as already_voted,
               SUM(CASE WHEN IFNULL(already_voted, 0)=0 AND status IN ('attempted','rejected') AND error IS NOT NULL AND error != '' AND error<>'нет доступных рабочих прокси' THEN 1 ELSE 0 END) as errors,
               SUM(CASE WHEN status='deferred' OR (status='attempted' AND error='нет доступных рабочих прокси') THEN 1 ELSE 0 END) as deferred
        FROM votes
        WHERE date(voted_at) >= ?
        GROUP BY date(voted_at)
        ORDER BY day
    """, ((get_now()-timedelta(days=6)).date().isoformat(),)).fetchall()
    return [dict(r) for r in rows]


# ─── Proxy Operations ───

_PROXY_PORT_PROTOCOL_HINTS = {
    80: "http",
    443: "http",
    1025: "socks5",
    1080: "socks5",
    1081: "socks5",
    4145: "socks5",
    4153: "socks5",
    8000: "http",
    8080: "http",
    8081: "http",
    8082: "http",
    8118: "http",
    8888: "http",
    9050: "socks5",
    9090: "http",
    9999: "http",
    10800: "socks5",
}


def _guess_proxy_scheme(port: int) -> str:
    return _PROXY_PORT_PROTOCOL_HINTS.get(port, "http")


def _proxy_exit_subnet(exit_ip: str) -> str:
    """Вернуть безопасный сетевой префикс для защиты от повторов MMOTOP."""
    try:
        address = ipaddress.ip_address((exit_ip or "").strip())
    except ValueError:
        return ""
    prefix = 24 if address.version == 4 else 64
    network = ipaddress.ip_network(f"{address}/{prefix}", strict=False)
    return str(network)


def record_proxy_exit_ip(proxy_str: str, exit_ip: str) -> bool:
    """Сохранить фактический внешний IP, не занимая его для голосования."""
    exit_ip = (exit_ip or "").strip()
    exit_subnet = _proxy_exit_subnet(exit_ip)
    if not exit_subnet:
        return False
    conn = get_db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            UPDATE proxies
            SET exit_ip=?, exit_subnet=?, exit_ip_checked_at=?
            WHERE proxy=?
            """,
            (exit_ip, exit_subnet, get_now().isoformat(), proxy_str),
        )
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        raise


def get_proxy_exit_ip(proxy_str: str) -> str:
    conn = get_db()
    row = conn.execute(
        "SELECT exit_ip FROM proxies WHERE proxy=?",
        (proxy_str,),
    ).fetchone()
    return (row["exit_ip"] or "") if row else ""


def claim_proxy_exit_ip(proxy_str: str, exit_ip: str,
                        strict_subnet: Optional[bool] = None) -> bool:
    """
    Атомарно закрепить внешний IP на 24 часа непосредственно перед отправкой.

    Строки прокси могут отличаться, но выходить через один и тот же IP. Поэтому
    блокировка выполняется по фактическому адресу, а не по host:port прокси.
    """
    exit_ip = (exit_ip or "").strip()
    exit_subnet = _proxy_exit_subnet(exit_ip)
    if not exit_subnet:
        return False
    if strict_subnet is None:
        strict_subnet = bool(getattr(config, "PROXY_STRICT_SUBNET_24", True))

    # Если IGNORE_IP_LIMIT=True — пропускаем проверку 24-часового лимита IP
    # и разрешаем использование любого прокси (для тестирования через HTTP).
    if getattr(config, "IGNORE_IP_LIMIT", False):
        conn = get_db()
        now = get_now()
        now_str = now.isoformat()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM proxy_ip_usage WHERE datetime(used_at) < datetime(?)", (now_str,))
            conn.execute(
                "INSERT INTO proxy_ip_usage (exit_ip, exit_subnet, proxy, used_at) VALUES (?, ?, ?, ?)",
                (exit_ip, exit_subnet, proxy_str, now_str),
            )
            conn.execute(
                """
                UPDATE proxies
                SET exit_ip=?, exit_subnet=?, exit_ip_checked_at=?, last_used=?
                WHERE proxy=?
                """,
                (exit_ip, exit_subnet, now_str, now_str, proxy_str),
            )
            conn.commit()
            return True
        except Exception:
            conn.rollback()
            raise

    conn = get_db()
    now = get_now()
    now_str = now.isoformat()
    cooldown_hours = int(getattr(config, "PROXY_IP_COOLDOWN_HOURS", 24))
    cutoff = (now - timedelta(hours=cooldown_hours)).isoformat()
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM proxy_ip_usage WHERE datetime(used_at) < datetime(?)", (cutoff,))
        conn.execute('DELETE FROM proxy_ip_reservations WHERE expires_at<=?', (now_str,))
        reservation = conn.execute("SELECT owner_pid,owner_thread,proxy FROM proxy_ip_reservations WHERE "
                                    "exit_ip=? OR (?=1 AND exit_subnet=?)",
                                    (exit_ip, int(strict_subnet), exit_subnet)).fetchall()
        if any(row['owner_pid'] != os.getpid() or row['owner_thread'] != threading.get_ident() or row['proxy'] != proxy_str for row in reservation):
            conn.commit()
            return False
        if strict_subnet:
            used = conn.execute(
                """
                SELECT id FROM proxy_ip_usage
                WHERE datetime(used_at) >= datetime(?)
                  AND (exit_ip=? OR exit_subnet=?)
                LIMIT 1
                """,
                (cutoff, exit_ip, exit_subnet),
            ).fetchone()
        else:
            used = conn.execute(
                """
                SELECT id FROM proxy_ip_usage
                WHERE datetime(used_at) >= datetime(?) AND exit_ip=?
                LIMIT 1
                """,
                (cutoff, exit_ip),
            ).fetchone()
        if used:
            conn.commit()
            return False

        conn.execute(
            "INSERT INTO proxy_ip_usage (exit_ip, exit_subnet, proxy, used_at) VALUES (?, ?, ?, ?)",
            (exit_ip, exit_subnet, proxy_str, now_str),
        )
        conn.execute('DELETE FROM proxy_ip_reservations WHERE exit_ip=? AND owner_pid=? AND owner_thread=? AND proxy=?',
                     (exit_ip, os.getpid(), threading.get_ident(), proxy_str))
        conn.execute(
            """
            UPDATE proxies
            SET exit_ip=?, exit_subnet=?, exit_ip_checked_at=?, last_used=?
            WHERE proxy=?
            """,
            (exit_ip, exit_subnet, now_str, now_str, proxy_str),
        )
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        raise


def reserve_proxy_exit_ip(proxy_str, exit_ip, minutes=15):
    """Временно занять IP до клика; вход в аккаунт не расходует его на сутки."""
    subnet = _proxy_exit_subnet(exit_ip)
    if not subnet:
        return False
    conn = get_db()
    now = get_now()
    cutoff = (now-timedelta(hours=config.PROXY_IP_COOLDOWN_HOURS)).isoformat()
    strict = int(config.PROXY_STRICT_SUBNET_24)
    try:
        conn.execute('BEGIN IMMEDIATE')
        conn.execute('DELETE FROM proxy_ip_reservations WHERE expires_at<=?', (now.isoformat(),))
        used = conn.execute('SELECT 1 FROM proxy_ip_usage WHERE used_at>=? '
                            'AND (exit_ip=? OR (?=1 AND exit_subnet=?))',
                            (cutoff, exit_ip, strict, subnet)).fetchone()
        leased = conn.execute('SELECT owner_pid,owner_thread,proxy FROM proxy_ip_reservations WHERE '
                              'exit_ip=? OR (?=1 AND exit_subnet=?)', (exit_ip, strict, subnet)).fetchall()
        if used or any(row['owner_pid'] != os.getpid() or row['owner_thread'] != threading.get_ident() or row['proxy'] != proxy_str for row in leased):
            conn.commit()
            return False
        until = (now+timedelta(minutes=minutes)).isoformat()
        conn.execute('INSERT INTO proxy_ip_reservations VALUES (?,?,?,?,?,?) '
                     'ON CONFLICT(exit_ip) DO UPDATE SET expires_at=excluded.expires_at',
                     (exit_ip, subnet, proxy_str, os.getpid(), threading.get_ident(), until))
        conn.execute('UPDATE proxies SET reserved_until=? WHERE proxy=?', (until, proxy_str))
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        raise


def _normalize_proxy(proxy_str: str) -> Optional[str]:
    """Parse common proxy formats and return a normalized scheme:// string."""
    if not proxy_str or not isinstance(proxy_str, str):
        return None
    s = proxy_str.strip()
    if not s:
        return None

    scheme = ""
    if "://" in s:
        scheme, s = s.split("://", 1)
        scheme = scheme.strip().lower()
        if scheme not in _VALID_PROXY_TYPES:
            return None

    if any(ch.isspace() for ch in s):
        return None

    user = ""
    pwd = ""
    if "@" in s:
        auth, host_port = s.rsplit("@", 1)
        auth_parts = auth.split(":", 1)
        if len(auth_parts) != 2 or not auth_parts[0] or not auth_parts[1]:
            return None
        user, pwd = auth_parts[0].strip(), auth_parts[1].strip()
        parts = host_port.split(":")
        if len(parts) != 2:
            return None
        host, port = parts[0].strip().lower(), parts[1].strip()
    else:
        parts = s.split(":")
        if len(parts) == 2:
            host, port = parts[0].strip().lower(), parts[1].strip()
        elif len(parts) == 4:
            host, port = parts[0].strip().lower(), parts[1].strip()
            user, pwd = parts[2].strip(), parts[3].strip()
            if not user or not pwd:
                return None
        else:
            return None

    if not host or not port.isdigit():
        return None
    port_i = int(port)
    if port_i < 1 or port_i > 65535:
        return None
    scheme = scheme or _guess_proxy_scheme(port_i)
    if user:
        return f"{scheme}://{user}:{pwd}@{host}:{port_i}"
    return f"{scheme}://{host}:{port_i}"


def _legacy_normalize_proxy(proxy_str: str) -> Optional[str]:
    """Backward-compatible parser kept for old data migrations."""
    if not proxy_str or not isinstance(proxy_str, str):
        return None
    s = proxy_str.strip()
    if not s:
        return None
    if "://" in s:
        s = s.split("://", 1)[1]
    if any(ch.isspace() for ch in s):
        return None
    parts = s.split(":")
    if len(parts) < 2 or len(parts) > 4:
        return None
    ip, port = parts[0].strip().lower(), parts[1].strip()
    if not ip or not port.isdigit():
        return None
    port_i = int(port)
    if port_i < 1 or port_i > 65535:
        return None
    if len(parts) == 2:
        return f"{ip}:{port_i}"
    user = parts[2].strip()
    if not user:
        return None
    if len(parts) == 3:
        return f"{ip}:{port_i}:{user}"
    pwd = parts[3].strip()
    if not pwd:
        return None
    return f"{ip}:{port_i}:{user}:{pwd}"


_VALID_PROXY_TYPES = {"http", "https", "socks5"}


def add_proxy(proxy_str: str, proxy_type: str = "http") -> bool:
    # Phase 2.5/2.6 - validate and normalize before insert
    ptype = (proxy_type or "http").strip().lower()
    if ptype not in _VALID_PROXY_TYPES:
        return False
    normalized = _normalize_proxy(proxy_str)
    if not normalized:
        return False
    ptype = normalized.split("://", 1)[0]
    conn = get_db()
    try:
        conn.execute(
            "INSERT OR IGNORE INTO proxies (proxy, type) VALUES (?, ?)",
            (normalized, ptype),
        )
        conn.commit()
        return True
    except Exception:
        return False


def get_proxies(status: str = "") -> list[dict]:
    conn = get_db()
    if status:
        if status in ("working", "failed"):
            rows = conn.execute(
                "SELECT * FROM proxies WHERE status=? ORDER BY score DESC, last_checked ASC", (status,)
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM proxies WHERE status=? ORDER BY last_checked ASC", (status,)
            ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM proxies ORDER BY status, score DESC, last_checked ASC"
        ).fetchall()
    return [dict(r) for r in rows]


def get_working_proxy(strict_24h: bool = True) -> Optional[str]:
    """Get a proxy that's confirmed working and NOT assigned to any account."""
    conn = get_db()
    now = get_now()
    now_str = now.isoformat()
    cooldown_cutoff = (
        now - timedelta(hours=int(getattr(config, "PROXY_IP_COOLDOWN_HOURS", 24)))
    ).isoformat()
    # 1. Предпочитать рабочие прокси, не использованные в настроенный период,
    #    и НЕ привязанные ни к одному аккаунту.
    strict_subnet = 1 if getattr(config, "PROXY_STRICT_SUBNET_24", True) else 0
    row = conn.execute("""
        SELECT p.proxy FROM proxies p
        WHERE p.status='working'
        AND (p.last_used IS NULL OR datetime(p.last_used) < datetime(?))
        AND (p.reserved_until IS NULL OR datetime(p.reserved_until) < datetime(?))
        AND p.proxy NOT IN (
            SELECT proxy FROM accounts WHERE proxy IS NOT NULL AND proxy != ''
        )
        AND NOT EXISTS (
            SELECT 1 FROM proxy_ip_usage u
            WHERE datetime(u.used_at) >= datetime(?)
              AND p.exit_ip != ''
              AND (
                  u.exit_ip = p.exit_ip
                  OR (? = 1 AND p.exit_subnet != '' AND u.exit_subnet = p.exit_subnet)
              )
        )
        ORDER BY CASE WHEN p.type IN ('http', 'https') THEN 0 ELSE 1 END ASC,
                 p.score DESC,
                 p.last_used ASC NULLS FIRST
        LIMIT 1
    """, (cooldown_cutoff, now_str, cooldown_cutoff, strict_subnet)).fetchone()
    
    if row:
        return row["proxy"]
        
    if strict_24h:
        return None
        
    # 2. Fall back to any working proxy sorted by score, and not currently reserved,
    #    and not assigned to any account.
    row = conn.execute("""
        SELECT p.proxy FROM proxies p
        WHERE p.status='working'
        AND (p.reserved_until IS NULL OR datetime(p.reserved_until) < datetime(?))
        AND p.proxy NOT IN (
            SELECT proxy FROM accounts WHERE proxy IS NOT NULL AND proxy != ''
        )
        AND NOT EXISTS (
            SELECT 1 FROM proxy_ip_usage u
            WHERE datetime(u.used_at) >= datetime(?)
              AND p.exit_ip != ''
              AND (
                  u.exit_ip = p.exit_ip
                  OR (? = 1 AND p.exit_subnet != '' AND u.exit_subnet = p.exit_subnet)
              )
        )
        ORDER BY CASE WHEN p.type IN ('http', 'https') THEN 0 ELSE 1 END ASC,
                 p.score DESC,
                 p.last_used ASC NULLS FIRST
        LIMIT 1
    """, (now_str, cooldown_cutoff, strict_subnet)).fetchone()
    return row["proxy"] if row else None


def force_reset_all_accounts():
    """Полный сброс перед повтором: ошибки аккаунтов, сегодняшние голоса, ожидания прокси и сверки ЛК."""
    conn = get_db()
    now = get_now()
    today = now.date().isoformat()
    now_iso = now.isoformat()
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("""
            UPDATE accounts
            SET status='active', last_vote=NULL, next_vote_allowed=NULL, votes_today=0
            WHERE deleted_at IS NULL AND status<>'deleted'
        """)
        conn.execute(
            "DELETE FROM votes WHERE substr(voted_at, 1, 10)=? OR status IN ('uncertain', 'deferred', 'submitted')",
            (today,),
        )
        conn.execute("DELETE FROM vote_confirmations WHERE vote_day=?", (today,))
        conn.execute("""
            UPDATE task_queue
            SET state='cancelled', owner_pid=NULL, next_attempt_at=NULL, attempts=0, fail_attempts=0,
                updated_at=?, finished_at=?, last_error='Сброшено администратором'
            WHERE kind='vote'
              AND (
                  substr(task_key, -10)=?
                  OR state IN ('running', 'sending', 'uncertain', 'failed', 'deferred', 'awaiting_confirm', 'completed')
              )
        """, (now_iso, now_iso, today))
        conn.execute("UPDATE proxies SET reserved_until=NULL WHERE reserved_until IS NOT NULL")
        conn.execute("DELETE FROM proxy_ip_reservations")
        conn.execute("DELETE FROM settings WHERE key='last_proxy_pool_prepare'")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    # Phase 2.3 - audit log
    try:
        add_audit_log(0, "force_reset_all_accounts", "Full reset: accounts, today votes, proxy/check waits cleared")
    except Exception:
        pass


def update_proxy_last_used(proxy_str: str):
    """Mark a proxy as used right now"""
    conn = get_db()
    conn.execute(
        "UPDATE proxies SET last_used=? WHERE proxy=?",
        (get_now().isoformat(), proxy_str)
    )
    conn.commit()


def reserve_proxy(proxy: str, minutes: int = 120):
    """Atomically reserve a proxy for N minutes. Insert if not exists."""
    conn = get_db()
    now = get_now()
    until = (now + timedelta(minutes=minutes)).isoformat()
    now_str = now.isoformat()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT id FROM proxies WHERE proxy=?", (proxy,)).fetchone()
        if row:
            conn.execute(
                "UPDATE proxies SET reserved_until=?, last_used=? WHERE id=?",
                (until, now_str, row["id"])
            )
        else:
            ptype = proxy.split("://", 1)[0].lower() if "://" in proxy else "http"
            if ptype not in _VALID_PROXY_TYPES:
                ptype = "http"
            conn.execute(
                "INSERT INTO proxies (proxy, type, status, reserved_until, last_used, score) VALUES (?, ?, 'working', ?, ?, 0)",
                (proxy, ptype, until, now_str)
            )
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        raise


def reserve_next_working_proxy(strict_24h: bool = True, minutes: int = 10) -> Optional[str]:
    """Atomically pick and reserve the next free working HTTP/HTTPS/SOCKS5 proxy."""
    conn = get_db()
    now = get_now()
    now_str = now.isoformat()
    until = (now + timedelta(minutes=minutes)).isoformat()
    cooldown_cutoff = (
        now - timedelta(hours=int(getattr(config, "PROXY_IP_COOLDOWN_HOURS", 24)))
    ).isoformat()
    last_used_filter = "AND (p.last_used IS NULL OR datetime(p.last_used) < datetime(?))" if strict_24h else ""
    params = []
    if strict_24h:
        params.append(cooldown_cutoff)
    params.extend([
        now_str,
        cooldown_cutoff,
        1 if getattr(config, "PROXY_STRICT_SUBNET_24", True) else 0,
    ])
    params.extend([now_str, 1 if config.PROXY_STRICT_SUBNET_24 else 0])

    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(f"""
            SELECT p.id, p.proxy FROM proxies p
            WHERE p.status='working'
            AND p.type IN ('http', 'https', 'socks5')
            {last_used_filter}
            AND (p.reserved_until IS NULL OR datetime(p.reserved_until) < datetime(?))
            AND p.proxy NOT IN (
                SELECT proxy FROM accounts
                WHERE proxy IS NOT NULL AND proxy != '' AND deleted_at IS NULL AND status != 'deleted'
            )
            AND NOT EXISTS (
                SELECT 1 FROM proxy_ip_usage u
                WHERE datetime(u.used_at) >= datetime(?)
                  AND p.exit_ip != ''
                  AND (
                      u.exit_ip = p.exit_ip
                      OR (? = 1 AND p.exit_subnet != '' AND u.exit_subnet = p.exit_subnet)
                  )
            )
            AND NOT EXISTS (
                SELECT 1 FROM proxy_ip_reservations r WHERE r.expires_at>?
                  AND (r.exit_ip=p.exit_ip OR (?=1 AND r.exit_subnet=p.exit_subnet))
            )
            ORDER BY p.score DESC,
                     p.last_used ASC NULLS FIRST
            LIMIT 1
        """, tuple(params)).fetchone()
        if not row:
            conn.commit()
            return None
        conn.execute(
            "UPDATE proxies SET reserved_until=? WHERE id=?",
            (until, row["id"]),
        )
        conn.commit()
        return row["proxy"]
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise


def reserve_working_proxy_for_check(minutes: int = 10) -> Optional[str]:
    """Зарезервировать любой рабочий HTTP/HTTPS/SOCKS5-прокси для чтения истории, не трогая личные прокси аккаунтов."""
    conn = get_db()
    now = get_now()
    until = (now + timedelta(minutes=minutes)).isoformat()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            """
            SELECT id, proxy FROM proxies
            WHERE status='working'
              AND type IN ('http', 'https', 'socks5')
              AND (reserved_until IS NULL OR datetime(reserved_until) < datetime(?))
              AND proxy NOT IN (
                  SELECT proxy FROM accounts
                  WHERE proxy IS NOT NULL AND proxy != '' AND deleted_at IS NULL AND status != 'deleted'
              )
            ORDER BY score DESC, last_checked DESC, id
            LIMIT 1
            """,
            (now.isoformat(),),
        ).fetchone()
        if not row:
            conn.commit()
            return None
        conn.execute(
            "UPDATE proxies SET reserved_until=? WHERE id=?",
            (until, row["id"]),
        )
        conn.commit()
        return row["proxy"]
    except Exception:
        conn.rollback()
        raise


def release_proxy(proxy_str: str):
    """Release a reserved proxy"""
    conn = get_db()
    conn.execute(
        "UPDATE proxies SET reserved_until=NULL WHERE proxy=?",
        (proxy_str,)
    )
    conn.execute('DELETE FROM proxy_ip_reservations WHERE proxy=? AND owner_pid=? AND owner_thread=?',
                 (proxy_str, os.getpid(), threading.get_ident()))
    conn.commit()


def update_proxy_status(proxy_id: int, status: str, response_time: int = 0):
    conn = get_db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT status, success_count, fail_count, avg_latency_ms, jitter_ms FROM proxies WHERE id=?",
            (proxy_id,)
        ).fetchone()

        success_count = 0
        fail_count = 0
        avg_latency_ms = 1000.0
        jitter_ms = 0.0

        if row:
            success_count = row["success_count"] or 0
            fail_count = row["fail_count"] or 0
            avg_latency_ms = row["avg_latency_ms"] or 1000.0
            jitter_ms = row["jitter_ms"] or 0.0

        if status == "working":
            success_count += 1
            if response_time > 0:
                if avg_latency_ms == 1000.0:
                    avg_latency_ms = float(response_time)
                else:
                    avg_latency_ms = 0.7 * avg_latency_ms + 0.3 * float(response_time)
                diff = abs(avg_latency_ms - float(response_time))
                jitter_ms = 0.7 * jitter_ms + 0.3 * diff
        elif status == "failed":
            fail_count += 1
            avg_latency_ms = min(avg_latency_ms + 500.0, 5000.0)

        # Calculate score
        total_attempts = success_count + fail_count
        success_rate = (success_count / total_attempts) if total_attempts > 0 else 0.5

        latency_score = 1000.0 / max(avg_latency_ms, 100.0)
        reliability_score = success_rate * 30.0
        penalty = fail_count * 5.0
        stability_penalty = jitter_ms / 50.0

        score = latency_score * 10.0 + reliability_score - penalty - stability_penalty

        now = get_now()
        delay_hours = min(168, 2 ** min(fail_count, 7)) if status == 'failed' else 1
        next_check = (now + timedelta(hours=delay_hours)).isoformat()
        conn.execute("""
            UPDATE proxies
            SET status=?, last_checked=?, response_time_ms=?,
                success_count=?, fail_count=?, avg_latency_ms=?,
                jitter_ms=?, score=?, last_latency_check=?, next_check_at=?
            WHERE id=?
        """, (
            status, now.isoformat(), response_time,
            success_count, fail_count, avg_latency_ms,
            jitter_ms, score, now.isoformat(), next_check, proxy_id
        ))
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def delete_proxy(proxy_id: int):
    conn = get_db()
    conn.execute("DELETE FROM proxies WHERE id=?", (proxy_id,))
    conn.commit()
    # Phase 2.3 - audit log
    try:
        add_audit_log(0, "proxy_deleted", f"proxy_id={proxy_id}")
    except Exception:
        pass


def delete_failed_proxies():
    conn = get_db()
    conn.execute("DELETE FROM proxies WHERE status='failed'")
    conn.commit()


def delete_all_proxies():
    conn = get_db()
    conn.execute("DELETE FROM proxies")
    conn.commit()


# ─── User Operations ───

def add_user(tg_id: int, nickname: str = "", is_admin: bool = False, trial_days: int = 7):
    conn = get_db()
    row = conn.execute("SELECT tg_id FROM users WHERE tg_id=?", (tg_id,)).fetchone()
    if not row:
        trial_until = (get_now() + timedelta(days=trial_days)).isoformat()
        conn.execute(
            "INSERT INTO users (tg_id, nickname, is_admin, trial_until, plan, status) VALUES (?, ?, ?, ?, 'trial', 'active')",
            (tg_id, nickname, 1 if is_admin else 0, trial_until)
        )
        conn.commit()
        # Seed log
        try:
            conn.execute(
                "INSERT INTO audit_logs (user_id, action, details) VALUES (?, ?, ?)",
                (tg_id, "user_registered", f"Trial plan activated until {trial_until}")
            )
            conn.commit()
        except:
            pass
    else:
        # User already exists, update name if needed
        conn.execute(
            "UPDATE users SET nickname=? WHERE tg_id=?",
            (nickname, tg_id)
        )
        conn.commit()


def get_user(tg_id: int) -> Optional[dict]:
    conn = get_db()
    row = conn.execute("SELECT * FROM users WHERE tg_id=?", (tg_id,)).fetchone()
    return dict(row) if row else None


def update_user_subscription(tg_id: int, plan: str, sub_days: int, limit: Optional[int] = None,
                               admin_id: Optional[int] = None, amount: Optional[str] = None):
    conn = get_db()
    sub_until = (get_now() + timedelta(days=sub_days)).isoformat()
    if limit is not None:
        conn.execute(
            "UPDATE users SET plan=?, subscription_until=?, trial_until=NULL, account_limit=? WHERE tg_id=?",
            (plan, sub_until, limit, tg_id)
        )
    else:
        conn.execute(
            "UPDATE users SET plan=?, subscription_until=?, trial_until=NULL WHERE tg_id=?",
            (plan, sub_until, tg_id)
        )
    conn.commit()
    conn.execute('INSERT INTO subscription_payments(user_id,admin_id,plan,days,amount,created_at) VALUES (?,?,?,?,?,?)',
                 (tg_id, admin_id, plan, sub_days, amount, get_now().isoformat()))
    conn.commit()
    from db.runtime import record_event
    record_event(tg_id, 'subscribed')
    limit_str = f", limit: {limit}" if limit is not None else ""
    # Phase 2.3 - record which admin made the change when known
    try:
        add_audit_log(
            tg_id,
            "subscription_updated",
            f"Plan: {plan}{limit_str}, active until {sub_until}",
            admin_id=admin_id,
        )
    except Exception:
        pass


def ban_user(tg_id: int, ban: bool = True, admin_id: Optional[int] = None):
    conn = get_db()
    status = 'banned' if ban else 'active'
    conn.execute(
        "UPDATE users SET status=? WHERE tg_id=?",
        (status, tg_id)
    )
    conn.commit()
    try:
        add_audit_log(
            tg_id,
            "user_banned" if ban else "user_unbanned",
            f"Status set to {status}",
            admin_id=admin_id,
        )
    except Exception:
        pass


def add_audit_log(user_id: int, action: str, details: str = "", admin_id: Optional[int] = None):
    """Write an entry to audit_logs. Pass admin_id when an admin made the change."""
    try:
        conn = get_db()
        conn.execute(
            "INSERT INTO audit_logs (user_id, action, details, admin_id) VALUES (?, ?, ?, ?)",
            (user_id, action, details, admin_id)
        )
        conn.commit()
    except Exception as e:
        logger.warning(f'Не удалось записать административный аудит: {e}')


def get_user_accounts_count(tg_id: int) -> int:
    conn = get_db()
    row = conn.execute(
        "SELECT COUNT(*) as count FROM accounts "
        "WHERE owner_tg_id=? AND (status != 'deleted' AND deleted_at IS NULL)",
        (tg_id,)
    ).fetchone()
    return row["count"] if row else 0


def is_email_registered(email: str) -> bool:
    conn = get_db()
    row = conn.execute(
        "SELECT id FROM accounts "
        "WHERE lower(email)=? AND (status != 'deleted' AND deleted_at IS NULL)",
        (email.strip().lower(),)
    ).fetchone()
    return row is not None


def is_admin(tg_id: int) -> bool:
    conn = get_db()
    row = conn.execute("SELECT is_admin, status FROM users WHERE tg_id=?", (tg_id,)).fetchone()
    return bool(row and row["is_admin"] == 1 and (row["status"] or "active") == "active")


# ─── Logging ───

def add_log(account_id: int, action: str, message: str = ""):
    conn = get_db()
    conn.execute(
        "INSERT INTO vote_log (account_id, action, message) VALUES (?, ?, ?)",
        (account_id, action, message)
    )
    conn.commit()


def get_recent_logs(limit: int = 30) -> list[dict]:
    conn = get_db()
    rows = conn.execute(
        "SELECT * FROM vote_log ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()
    return [dict(r) for r in rows]


# ─── Settings ───

def set_setting(key: str, value: str):
    conn = get_db()
    conn.execute(
        "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, value)
    )
    conn.commit()


def get_setting(key: str, default: str = "") -> str:
    conn = get_db()
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def reset_daily_votes():
    """Reset votes_today count to 0 for all accounts"""
    conn = get_db()
    conn.execute("UPDATE accounts SET votes_today = 0")
    conn.commit()
    # Phase 2.3 - audit log (system action; no specific user/admin)
    try:
        add_audit_log(0, "daily_votes_reset", "All accounts votes_today reset to 0")
    except Exception:
        pass


def check_trial_abuse(type_str: str, value: str, tg_id: int) -> bool:
    """
    Returns True if this value (email or nickname) was previously registered by another user.
    If not seen before, inserts it for the current user.
    """
    conn = get_db()
    val_clean = value.strip().lower()
    row = conn.execute(
        "SELECT first_tg_id FROM trial_abuse_prevention WHERE type=? AND value=?",
        (type_str, val_clean)
    ).fetchone()
    if row:
        return row["first_tg_id"] != tg_id
    
    # Record it
    conn.execute(
        "INSERT INTO trial_abuse_prevention (type, value, first_tg_id) VALUES (?, ?, ?)",
        (type_str, val_clean, tg_id)
    )
    conn.commit()
    return False


def is_value_active_elsewhere(type_str: str, value: str, tg_id: int) -> bool:
    """Returns True if the email or nickname is currently registered by another user active in the accounts database"""
    conn = get_db()
    val_clean = value.strip().lower()
    if type_str == "email":
        row = conn.execute(
            "SELECT owner_tg_id FROM accounts "
            "WHERE lower(email)=? AND owner_tg_id != ? AND (status != 'deleted' AND deleted_at IS NULL)",
            (val_clean, tg_id)
        ).fetchone()
    else: # nickname
        row = conn.execute(
            "SELECT owner_tg_id FROM accounts "
            "WHERE lower(nickname)=? AND owner_tg_id != ? AND (status != 'deleted' AND deleted_at IS NULL)",
            (val_clean, tg_id)
        ).fetchone()
    return row is not None


def get_user_limit(tg_id: int) -> int:
    """Returns account slot limit for a specific user ID, defaulting to 3"""
    conn = get_db()
    row = conn.execute("SELECT plan, account_limit FROM users WHERE tg_id=?", (tg_id,)).fetchone()
    if row:
        limit = row["account_limit"]
        if limit is not None and limit > 0:
            return limit
        # Fallback
        plan = row["plan"] or "trial"
        limits = {"trial": 3, "start": 5, "standard": 15, "premium": 50}
        return limits.get(plan.lower(), 3)
    return 3


def add_promo_nick(nick: str, owner_tg_id: int) -> int:
    """Add a new promo nickname for a user"""
    conn = get_db()
    # Check limit first
    limit = get_user_limit(owner_tg_id)
    nicks = get_user_promo_nicks(owner_tg_id)
    if len(nicks) >= limit:
        raise ValueError(f"Лимит персонажей для промокодов исчерпан ({len(nicks)}/{limit}).")
        
    nick_clean = nick.strip()
    if not nick_clean:
        raise ValueError("Имя персонажа не может быть пустым.")
        
    try:
        cursor = conn.execute(
            "INSERT INTO promo_nicks (nick, owner_tg_id) VALUES (?, ?)",
            (nick_clean, owner_tg_id)
        )
        conn.commit()
        return cursor.lastrowid
    except sqlite3.IntegrityError:
        raise ValueError(f"Персонаж с ником '{nick_clean}' уже зарегистрирован в боте.")


def delete_promo_nick(nick_id: int, owner_tg_id: int) -> bool:
    """Delete a promo nickname of a user"""
    conn = get_db()
    cursor = conn.execute(
        "DELETE FROM promo_nicks WHERE id=? AND owner_tg_id=?",
        (nick_id, owner_tg_id)
    )
    conn.commit()
    return cursor.rowcount > 0


def get_user_promo_nicks(owner_tg_id: int) -> list[dict]:
    """Get all promo nicknames for a user"""
    conn = get_db()
    rows = conn.execute(
        "SELECT * FROM promo_nicks WHERE owner_tg_id=? ORDER BY nick",
        (owner_tg_id,)
    ).fetchall()
    return [dict(r) for r in rows]


def get_all_promo_nicks() -> list[dict]:
    """Get all promo nicknames in the database"""
    conn = get_db()
    rows = conn.execute("SELECT * FROM promo_nicks ORDER BY nick").fetchall()
    return [dict(r) for r in rows]


def save_promo_history(nick: str, tab_index: int, promo: str, link: str, status: str, error: str = ""):
    """Save promo code submit result"""
    conn = get_db()
    nick_row = conn.execute(
        "SELECT id, owner_tg_id FROM promo_nicks WHERE nick=?",
        (nick,),
    ).fetchone()
    nick_id = nick_row["id"] if nick_row else 0
    owner_tg_id = nick_row["owner_tg_id"] if nick_row else 0
    conn.execute(
        "INSERT INTO promo_history (nick, nick_id, owner_tg_id, tab_index, promo, link, status, error, sent_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (nick, nick_id, owner_tg_id, tab_index, promo, link, status, error, get_now().isoformat())
    )
    conn.commit()


def get_promo_history_for_user(owner_tg_id: int) -> list[dict]:
    """Get user's promo code activation history for today"""
    conn = get_db()
    today = get_now().strftime("%Y-%m-%d")
    rows = conn.execute("""
        SELECT h.* 
        FROM promo_history h
        WHERE h.owner_tg_id = ?
        AND date(h.sent_at) = ?
        ORDER BY h.sent_at DESC, h.id DESC
    """, (owner_tg_id, today)).fetchall()
    return [dict(r) for r in rows]


def get_all_success_promo_history_today() -> dict[str, set[int]]:
    """Get all successful promo activations for today mapped by nick -> set of tab_indices"""
    conn = get_db()
    today = get_now().strftime("%Y-%m-%d")
    rows = conn.execute("""
        SELECT nick, tab_index FROM promo_history 
        WHERE date(sent_at) = ? 
        AND status = 'success'
    """, (today,)).fetchall()
    
    res = {}
    for r in rows:
        nick = r["nick"]
        tab = r["tab_index"]
        if nick not in res:
            res[nick] = set()
        res[nick].add(tab)
    return res


def clear_promo_history_today():
    """Совместимый старый вызов: успешные и неопределённые отправки не удаляются."""
    conn = get_db()
    today = get_now().date().isoformat()
    conn.execute("DELETE FROM promo_history WHERE date(sent_at)=? AND status NOT IN ('success','uncertain')", (today,))
    conn.commit()
