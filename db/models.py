"""
Database models for MMOVote
SQLite-based, simple and portable for both VPS and Termux
"""
import sqlite3
import threading
import logging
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
            last_used TIMESTAMP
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

        CREATE INDEX IF NOT EXISTS idx_accounts_owner ON accounts(owner_tg_id);
        CREATE INDEX IF NOT EXISTS idx_accounts_status ON accounts(status);
        CREATE INDEX IF NOT EXISTS idx_accounts_last_vote ON accounts(last_vote);
        CREATE INDEX IF NOT EXISTS idx_votes_account_id ON votes(account_id);
        CREATE INDEX IF NOT EXISTS idx_votes_voted_at ON votes(voted_at);
        CREATE INDEX IF NOT EXISTS idx_votes_confirmed ON votes(confirmed);
        CREATE INDEX IF NOT EXISTS idx_proxies_status ON proxies(status);
    """)
    conn.commit()

    # Migration: Add last_used column if it does not exist
    try:
        conn.execute("ALTER TABLE proxies ADD COLUMN last_used TIMESTAMP")
        conn.commit()
    except sqlite3.OperationalError:
        pass


# ─── Account Operations ───

def add_account(email: str, password: str, nickname: str = "",
                server_id: str = "", proxy: str = "",
                owner_tg_id: int = 0) -> int:
    conn = get_db()
    encrypted_password = encrypt_password(password)
    c = conn.execute(
        "INSERT INTO accounts (email, password, nickname, server_id, proxy, owner_tg_id) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (email, encrypted_password, nickname, server_id or config.SERVER_ID, proxy, owner_tg_id)
    )
    conn.commit()
    return c.lastrowid


def get_account(account_id: int) -> Optional[dict]:
    conn = get_db()
    row = conn.execute("SELECT * FROM accounts WHERE id=?", (account_id,)).fetchone()
    if row:
        acc = dict(row)
        acc["password"] = decrypt_password(acc["password"])
        return acc
    return None


def get_all_accounts(status: str = "") -> list[dict]:
    conn = get_db()
    if status:
        rows = conn.execute("SELECT * FROM accounts WHERE status=? ORDER BY id", (status,)).fetchall()
    else:
        rows = conn.execute("SELECT * FROM accounts ORDER BY id").fetchall()
    
    result = []
    for r in rows:
        acc = dict(r)
        acc["password"] = decrypt_password(acc["password"])
        result.append(acc)
    return result


def get_active_accounts() -> list[dict]:
    """Get accounts that are ready to vote today"""
    conn = get_db()
    today = get_now().strftime("%Y-%m-%d")
    rows = conn.execute("""
        SELECT a.* FROM accounts a
        WHERE a.status = 'active'
        AND (a.last_vote IS NULL 
             OR date(a.last_vote) < ?)
        ORDER BY CASE WHEN a.last_vote IS NULL THEN 0 ELSE 1 END, a.last_vote ASC
    """, (today,)).fetchall()
    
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
    conn = get_db()
    conn.execute("DELETE FROM votes WHERE account_id=?", (account_id,))
    conn.execute("DELETE FROM accounts WHERE id=?", (account_id,))
    conn.commit()


# ─── Vote Operations ───

def add_vote(account_id: int, server_id: str, nickname: str,
             screenshot_path: str = "", error: str = "") -> int:
    conn = get_db()
    c = conn.execute(
        "INSERT INTO votes (account_id, server_id, nickname, voted_at, screenshot_path, error) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (account_id, server_id, nickname, get_now().isoformat(), screenshot_path, error)
    )
    conn.commit()
    return c.lastrowid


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
        WHERE v.confirmed = 0 AND v.voted_at < ?
        ORDER BY v.voted_at
    """, (cutoff,)).fetchall()
    return [dict(r) for r in rows]


def get_today_stats() -> dict:
    conn = get_db()
    today = get_now().strftime("%Y-%m-%d")
    
    total = conn.execute("SELECT COUNT(*) as c FROM accounts").fetchone()["c"]
    active = conn.execute("SELECT COUNT(*) as c FROM accounts WHERE status='active'").fetchone()["c"]
    votes_today = conn.execute(
        "SELECT COUNT(*) as c FROM votes WHERE date(voted_at)=?", (today,)
    ).fetchone()["c"]
    confirmed = conn.execute(
        "SELECT COUNT(*) as c FROM votes WHERE date(voted_at)=? AND confirmed=1", (today,)
    ).fetchone()["c"]
    errors = conn.execute(
        "SELECT COUNT(*) as c FROM votes WHERE date(voted_at)=? AND error IS NOT NULL AND error != ''", 
        (today,)
    ).fetchone()["c"]
    
    return {
        "total": total,
        "active": active,
        "votes_today": votes_today,
        "confirmed": confirmed,
        "errors": errors,
    }


def get_weekly_report() -> list[dict]:
    conn = get_db()
    rows = conn.execute("""
        SELECT date(voted_at) as day, COUNT(*) as votes, 
               SUM(CASE WHEN confirmed=1 THEN 1 ELSE 0 END) as confirmed
        FROM votes
        WHERE voted_at > date('now', '-7 days')
        GROUP BY date(voted_at)
        ORDER BY day
    """).fetchall()
    return [dict(r) for r in rows]


# ─── Proxy Operations ───

def add_proxy(proxy_str: str, proxy_type: str = "http") -> bool:
    conn = get_db()
    try:
        conn.execute(
            "INSERT OR IGNORE INTO proxies (proxy, type) VALUES (?, ?)",
            (proxy_str, proxy_type)
        )
        conn.commit()
        return True
    except:
        return False


def get_proxies(status: str = "") -> list[dict]:
    conn = get_db()
    if status:
        rows = conn.execute(
            "SELECT * FROM proxies WHERE status=? ORDER BY last_checked ASC", (status,)
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM proxies ORDER BY status, last_checked ASC"
        ).fetchall()
    return [dict(r) for r in rows]


def get_working_proxy(strict_24h: bool = True) -> Optional[str]:
    """Get a proxy that's confirmed working and hasn't been used recently"""
    conn = get_db()
    # 1. Prefer working proxies that haven't been used in the last 24 hours
    row = conn.execute("""
        SELECT proxy FROM proxies 
        WHERE status='working' 
        AND (last_used IS NULL OR datetime(last_used) < datetime('now', '-24 hours'))
        ORDER BY CASE WHEN type IN ('http', 'https') THEN 0 ELSE 1 END ASC,
                 last_used ASC NULLS FIRST,
                 response_time_ms ASC
        LIMIT 1
    """).fetchone()
    
    if row:
        return row["proxy"]
        
    if strict_24h:
        return None
        
    # 2. Fall back to any working proxy sorted by last_used ASC (least recently used)
    row = conn.execute("""
        SELECT proxy FROM proxies 
        WHERE status='working' 
        ORDER BY CASE WHEN type IN ('http', 'https') THEN 0 ELSE 1 END ASC,
                 last_used ASC NULLS FIRST,
                 response_time_ms ASC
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
    conn.execute(
        "UPDATE proxies SET status=?, last_checked=?, response_time_ms=? WHERE id=?",
        (status, get_now().isoformat(), response_time, proxy_id)
    )
    conn.commit()


def delete_proxy(proxy_id: int):
    conn = get_db()
    conn.execute("DELETE FROM proxies WHERE id=?", (proxy_id,))
    conn.commit()


def delete_failed_proxies():
    conn = get_db()
    conn.execute("DELETE FROM proxies WHERE status='failed'")
    conn.commit()


def delete_all_proxies():
    conn = get_db()
    conn.execute("DELETE FROM proxies")
    conn.commit()


# ─── User Operations ───

def add_user(tg_id: int, nickname: str = "", is_admin: bool = False):
    conn = get_db()
    conn.execute(
        "INSERT OR IGNORE INTO users (tg_id, nickname, is_admin) VALUES (?, ?, ?)",
        (tg_id, nickname, 1 if is_admin else 0)
    )
    conn.commit()


def get_user(tg_id: int) -> Optional[dict]:
    conn = get_db()
    row = conn.execute("SELECT * FROM users WHERE tg_id=?", (tg_id,)).fetchone()
    return dict(row) if row else None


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
