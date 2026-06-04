"""
Database models for MMOVote
SQLite-based, simple and portable for both VPS and Termux
"""
import sqlite3
import threading
import logging
import re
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
        # Set config key dynamically
        config.DB_ENCRYPTION_KEY = key
        # Attempt to write it to .env so it persists
        try:
            env_path = Path(__file__).parent.parent / ".env"
            if env_path.exists():
                with open(env_path, "a", encoding="utf-8") as f:
                    f.write(f"\nDB_ENCRYPTION_KEY={key}\n")
                logger.info("Generated new DB_ENCRYPTION_KEY and appended to .env")
        except Exception as e:
            logger.warning(f"Failed to append generated DB_ENCRYPTION_KEY to .env: {e}")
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
        logger.error(f"Encryption failed: {e}")
        return password


def decrypt_password(encrypted_password: str) -> str:
    if not encrypted_password:
        return ""
    try:
        from cryptography.fernet import Fernet
        key = _get_or_create_encryption_key()
        f = Fernet(key)
        return f.decrypt(encrypted_password.encode()).decode()
    except Exception:
        # Fallback if the password is still in plaintext (backwards compatibility)
        return encrypted_password


def get_now() -> datetime:
    """Get current time in Moscow Standard Time (MSK) as a naive datetime object"""
    import pytz
    tz = pytz.timezone("Europe/Moscow")
    return datetime.now(tz).replace(tzinfo=None)



def get_db() -> sqlite3.Connection:
    """Thread-safe database connection"""
    if not hasattr(_local, "conn") or _local.conn is None:
        _local.conn = sqlite3.connect(config.DATABASE, timeout=30.0)
        _local.conn.row_factory = sqlite3.Row
        _local.conn.execute("PRAGMA journal_mode=WAL")
        _local.conn.execute("PRAGMA foreign_keys=ON")
    return _local.conn


def init_db():
    """Create tables if they don't exist"""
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
            avg_latency_ms REAL DEFAULT 1000,
            success_count INTEGER DEFAULT 0,
            fail_count INTEGER DEFAULT 0,
            last_latency_check TIMESTAMP,
            score REAL DEFAULT 0,
            jitter_ms REAL DEFAULT 0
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
        CREATE INDEX IF NOT EXISTS idx_proxies_status_score ON proxies(status, score DESC);
        CREATE INDEX IF NOT EXISTS idx_audit_logs_user_created ON audit_logs(user_id, created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_votes_confirmed_voted ON votes(confirmed, voted_at);

        CREATE TABLE IF NOT EXISTS trial_abuse_prevention (
            type TEXT NOT NULL,
            value TEXT NOT NULL,
            first_tg_id INTEGER NOT NULL,
            registered_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (type, value)
        );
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
        logger.warning(f"Failed to create/seed schema_version: {e}")

    # Migration: Add scoring columns to proxies table
    for col, definition in [
        ("avg_latency_ms", "REAL DEFAULT 1000"),
        ("success_count", "INTEGER DEFAULT 0"),
        ("fail_count", "INTEGER DEFAULT 0"),
        ("last_latency_check", "TIMESTAMP"),
        ("score", "REAL DEFAULT 0"),
        ("jitter_ms", "REAL DEFAULT 0")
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

    # Backfill trial_until for existing users (set 7-day trial if NULL)
    try:
        conn.execute(
            "UPDATE users SET trial_until = ? WHERE trial_until IS NULL",
            ((get_now() + timedelta(days=7)).isoformat(),)
        )
        conn.commit()
    except Exception as e:
        logger.warning(f"Failed to backfill users.trial_until: {e}")

    # Seed users table from accounts table (for backward compatibility)
    try:
        conn.execute("""
            INSERT OR IGNORE INTO users (tg_id, nickname, trial_until, plan)
            SELECT DISTINCT owner_tg_id, 'User_' || owner_tg_id, ?, 'trial'
            FROM accounts WHERE owner_tg_id > 0
        """, ((get_now() + timedelta(days=7)).isoformat(),))
        conn.commit()
    except Exception as e:
        logger.warning(f"Failed to seed users from accounts: {e}")


# ─── Account Operations ───

def add_account(email: str, password: str, nickname: str = "",
                server_id: str = "", proxy: str = "",
                owner_tg_id: int = 0) -> int:
    # Phase 2.4 - validate nickname: strip, length-limit, strip markdown/control chars
    nickname = (nickname or "").strip()[:64]
    nickname = re.sub(r'[\x00-\x1f*_`\[\]\\]', '', nickname)

    conn = get_db()
    encrypted_password = encrypt_password(password)
    c = conn.execute(
        "INSERT INTO accounts (email, password, nickname, server_id, proxy, owner_tg_id) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (email, encrypted_password, nickname, server_id or config.SERVER_ID, proxy, owner_tg_id)
    )
    conn.commit()
    account_id = c.lastrowid
    # Phase 2.3 - audit log for account creation
    try:
        add_audit_log(owner_tg_id, "account_added", f"account_id={account_id}, email={email}")
    except Exception:
        pass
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
            "SELECT * FROM accounts WHERE status != 'deleted' AND deleted_at IS NULL ORDER BY id"
        ).fetchall()

    result = []
    for r in rows:
        acc = dict(r)
        acc["password"] = decrypt_password(acc["password"])
        result.append(acc)
    return result


def get_active_accounts() -> list[dict]:
    """Get accounts that are ready to vote today and belong to active subscribers/trials."""
    # Phase 2.1 - exclude soft-deleted accounts; the INNER JOIN with users also
    # acts as a de-facto orphan check for accounts.owner_tg_id.
    conn = get_db()
    today = get_now().strftime("%Y-%m-%d")
    now_str = get_now().isoformat()
    rows = conn.execute("""
        SELECT a.* FROM accounts a
        JOIN users u ON a.owner_tg_id = u.tg_id
        WHERE a.status = 'active'
        AND a.deleted_at IS NULL
        AND u.status = 'active'
        AND (
            datetime(u.trial_until) >= datetime(?)
            OR datetime(u.subscription_until) >= datetime(?)
        )
        AND (a.last_vote IS NULL
             OR date(a.last_vote) < ?)
        ORDER BY CASE WHEN a.last_vote IS NULL THEN 0 ELSE 1 END, a.last_vote ASC
    """, (now_str, now_str, today)).fetchall()

    result = []
    for r in rows:
        acc = dict(r)
        acc["password"] = decrypt_password(acc["password"])
        result.append(acc)
    return result


def update_account_status(account_id: int, status: str, votes_today: int = 0):
    conn = get_db()
    conn.execute(
        "UPDATE accounts SET status=?, votes_today=? WHERE id=?",
        (status, votes_today, account_id)
    )
    conn.commit()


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
        status_to_set = 'active'
        if error == 'account_not_activated':
            status_to_set = 'unactivated'
        elif error:
            status_to_set = 'error'

        conn.execute("""
            UPDATE accounts 
            SET status=? WHERE id=?
        """, (status_to_set, account_id))
        if error:
            add_log(account_id, "vote_error", error[:200])
    conn.commit()


def reset_all_account_statuses():
    """Reset status of error accounts to 'active' and clear last_vote so they can retry"""
    conn = get_db()
    conn.execute("""
        UPDATE accounts 
        SET status='active', last_vote=NULL 
        WHERE status='error'
    """)
    conn.commit()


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
             already_voted: bool = False) -> int:
    conn = get_db()
    c = conn.execute(
        "INSERT INTO votes (account_id, server_id, nickname, voted_at, screenshot_path, already_voted, error) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            account_id,
            server_id,
            nickname,
            get_now().isoformat(),
            screenshot_path,
            1 if already_voted else 0,
            error,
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

    vote_id = add_vote(
        account_id=account["id"],
        server_id=actual_server_id,
        nickname=actual_nickname,
        screenshot_path=result.get("screenshot", ""),
        error=error,
        already_voted=already_voted,
    )

    if success and already_voted:
        mark_account_already_voted(account["id"], proxy=result.get("proxy", ""))
    elif success:
        update_account_after_vote(account["id"], success=True, proxy=result.get("proxy", ""))
    else:
        update_account_after_vote(account["id"], success=False, error=error)

    result["vote_id"] = vote_id
    result["account_email"] = account.get("email", "")
    return vote_id


def confirm_vote(vote_id: int):
    """Mark vote as confirmed (after 1 hour check)"""
    conn = get_db()
    conn.execute(
        "UPDATE votes SET confirmed=1, confirmed_at=? WHERE id=?",
        (get_now().isoformat(), vote_id)
    )
    conn.commit()


def get_unconfirmed_votes() -> list[dict]:
    """Get votes that need confirmation check (older than 55 min)"""
    conn = get_db()
    cutoff = (get_now() - timedelta(minutes=55)).isoformat()
    rows = conn.execute("""
        SELECT v.*, a.email, a.password, a.proxy 
        FROM votes v JOIN accounts a ON v.account_id = a.id
        WHERE v.confirmed = 0
        AND IFNULL(v.already_voted, 0) = 0
        AND (v.error IS NULL OR v.error = '')
        AND v.voted_at < ?
        ORDER BY v.voted_at
    """, (cutoff,)).fetchall()
    result = []
    for r in rows:
        vote = dict(r)
        vote["password"] = decrypt_password(vote["password"])
        result.append(vote)
    return result


def get_today_stats() -> dict:
    conn = get_db()
    today = get_now().strftime("%Y-%m-%d")
    
    total = conn.execute(
        "SELECT COUNT(*) as c FROM accounts WHERE status != 'deleted' AND deleted_at IS NULL"
    ).fetchone()["c"]
    active = conn.execute(
        "SELECT COUNT(*) as c FROM accounts WHERE status='active' AND deleted_at IS NULL"
    ).fetchone()["c"]
    attempts_today = conn.execute(
        "SELECT COUNT(*) as c FROM votes WHERE date(voted_at)=?", (today,)
    ).fetchone()["c"]
    votes_today = conn.execute(
        "SELECT COUNT(*) as c FROM votes WHERE date(voted_at)=? "
        "AND IFNULL(already_voted, 0)=0 AND (error IS NULL OR error='')",
        (today,)
    ).fetchone()["c"]
    confirmed = conn.execute(
        "SELECT COUNT(*) as c FROM votes WHERE date(voted_at)=? AND confirmed=1", (today,)
    ).fetchone()["c"]
    errors = conn.execute(
        "SELECT COUNT(*) as c FROM votes WHERE date(voted_at)=? "
        "AND IFNULL(already_voted, 0)=0 AND error IS NOT NULL AND error != ''",
        (today,)
    ).fetchone()["c"]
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
        "already_voted": already_voted,
    }


def get_weekly_report() -> list[dict]:
    conn = get_db()
    rows = conn.execute("""
        SELECT date(voted_at) as day,
               COUNT(*) as attempts,
               SUM(CASE WHEN IFNULL(already_voted, 0)=0 AND (error IS NULL OR error='') THEN 1 ELSE 0 END) as votes,
               SUM(CASE WHEN confirmed=1 THEN 1 ELSE 0 END) as confirmed,
               SUM(CASE WHEN IFNULL(already_voted, 0)=1 THEN 1 ELSE 0 END) as already_voted,
               SUM(CASE WHEN IFNULL(already_voted, 0)=0 AND error IS NOT NULL AND error != '' THEN 1 ELSE 0 END) as errors
        FROM votes
        WHERE voted_at > date('now', '-7 days')
        GROUP BY date(voted_at)
        ORDER BY day
    """).fetchall()
    return [dict(r) for r in rows]


# ─── Proxy Operations ───

def _normalize_proxy(proxy_str: str) -> Optional[str]:
    """Parse common proxy formats and return a normalized scheme:// string."""
    if not proxy_str or not isinstance(proxy_str, str):
        return None
    s = proxy_str.strip()
    if not s:
        return None

    scheme = "http"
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


_VALID_PROXY_TYPES = {"http", "https", "socks4", "socks5"}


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
    """Get a proxy that's confirmed working and hasn't been used recently, sorted by score"""
    conn = get_db()
    # 1. Prefer working proxies that haven't been used in the last 24 hours, sorted by score
    row = conn.execute("""
        SELECT proxy FROM proxies 
        WHERE status='working' 
        AND (last_used IS NULL OR datetime(last_used) < datetime('now', '-24 hours'))
        ORDER BY CASE WHEN type IN ('http', 'https') THEN 0 ELSE 1 END ASC,
                 score DESC,
                 last_used ASC NULLS FIRST
        LIMIT 1
    """).fetchone()
    
    if row:
        return row["proxy"]
        
    if strict_24h:
        return None
        
    # 2. Fall back to any working proxy sorted by score
    row = conn.execute("""
        SELECT proxy FROM proxies 
        WHERE status='working' 
        ORDER BY CASE WHEN type IN ('http', 'https') THEN 0 ELSE 1 END ASC,
                 score DESC,
                 last_used ASC NULLS FIRST
        LIMIT 1
    """).fetchone()
    return row["proxy"] if row else None


def force_reset_all_accounts():
    """Forcefully reset all accounts' last_vote to NULL, votes_today to 0, and status to active"""
    conn = get_db()
    conn.execute("""
        UPDATE accounts
        SET status='active', last_vote=NULL, votes_today=0
    """)
    conn.commit()
    # Phase 2.3 - audit log
    try:
        add_audit_log(0, "force_reset_all_accounts", "All accounts reset to active")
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


def update_proxy_status(proxy_id: int, status: str, response_time: int = 0):
    conn = get_db()
    row = conn.execute(
        "SELECT success_count, fail_count, avg_latency_ms, jitter_ms FROM proxies WHERE id=?",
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

    conn.execute("""
        UPDATE proxies
        SET status=?, last_checked=?, response_time_ms=?,
            success_count=?, fail_count=?, avg_latency_ms=?,
            jitter_ms=?, score=?, last_latency_check=?
        WHERE id=?
    """, (
        status, get_now().isoformat(), response_time,
        success_count, fail_count, avg_latency_ms,
        jitter_ms, score, get_now().isoformat(), proxy_id
    ))
    conn.commit()
    # Phase 2.3 - audit log
    try:
        add_audit_log(
            0,
            "proxy_status_updated",
            f"proxy_id={proxy_id}, status={status}, rt={response_time}ms, score={score:.2f}",
        )
    except Exception:
        pass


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
                               admin_id: Optional[int] = None):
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
        logger.warning(f"Failed to write audit log: {e}")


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
    row = conn.execute("SELECT is_admin FROM users WHERE tg_id=?", (tg_id,)).fetchone()
    return row and row["is_admin"] == 1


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
