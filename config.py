"""MMOVote Configuration — loaded from .env with overrides"""
import os
import re
from pathlib import Path
from dotenv import load_dotenv

# Load .env from the project directory
_env_path = Path(__file__).parent / ".env"
load_dotenv(_env_path)


def _env_int(name: str, default: int, minimum: int = None, maximum: int = None) -> int:
    raw = os.getenv(name, str(default)).strip()
    try:
        value = int(raw)
    except ValueError as e:
        raise ValueError(f"Настройка {name} должна быть целым числом, получено: {raw!r}") from e
    if minimum is not None and value < minimum:
        raise ValueError(f"Настройка {name} должна быть не меньше {minimum}")
    if maximum is not None and value > maximum:
        raise ValueError(f"Настройка {name} должна быть не больше {maximum}")
    return value


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name, "True" if default else "False").strip().lower()
    if raw not in ("true", "1", "yes", "false", "0", "no"):
        raise ValueError(f"Настройка {name} должна быть True или False")
    return raw in ("true", "1", "yes")


def _env_id_list(name: str) -> list[int]:
    result = []
    for item in os.getenv(name, "").split(","):
        item = item.strip()
        if not item:
            continue
        try:
            result.append(int(item))
        except ValueError as e:
            raise ValueError(f"Настройка {name} содержит некорректный Telegram ID: {item!r}") from e
    return result

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_IDS = _env_id_list("ADMIN_IDS")
ADMIN_CONTACT_URL = os.getenv("ADMIN_CONTACT_URL", "https://t.me/HungryMen1").strip()
API_ID_ENV = os.getenv("API_ID")
API_ID = _env_int("API_ID", 0, minimum=0) or None if API_ID_ENV and API_ID_ENV.strip() else None
API_HASH = os.getenv("API_HASH", "").strip() or None
GITHUB_REPO = os.getenv("GITHUB_REPO", "")
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "")
PROXY_FILE = os.getenv("PROXY_FILE", "proxies.txt")
USE_PROXY = _env_bool("USE_PROXY", True)
DATABASE = os.getenv("DATABASE", "mmovote.db")
CHROMIUM_PATH = os.getenv("CHROMIUM_PATH", "")
BROWSER_CHANNEL = os.getenv("BROWSER_CHANNEL", "chrome").strip()
_HEADLESS_REQUESTED = _env_bool("HEADLESS", True)
ALLOW_VISIBLE_BROWSER = _env_bool("ALLOW_VISIBLE_BROWSER", False)
# Видимое окно Chromium разрешается только двойным явным переключателем.
# Это исключает случайное мигание браузера из-за старого HEADLESS=False в .env.
HEADLESS = _HEADLESS_REQUESTED or not ALLOW_VISIBLE_BROWSER
SELENIUM_TIMEOUT = _env_int("SELENIUM_TIMEOUT", 30, minimum=5, maximum=180)
TURNSTILE_VISIBLE_WAIT_MS = _env_int("TURNSTILE_VISIBLE_WAIT_MS", 8000, minimum=1000, maximum=30000)
TURNSTILE_TOKEN_WAIT_MS = _env_int("TURNSTILE_TOKEN_WAIT_MS", 20000, minimum=3000, maximum=60000)
TURNSTILE_PASSIVE_WAIT_MS = _env_int("TURNSTILE_PASSIVE_WAIT_MS", 15000, minimum=3000, maximum=60000)
VOTE_DELAY_MIN = _env_int("VOTE_DELAY_MIN", 10, minimum=0, maximum=300)
VOTE_DELAY_MAX = _env_int("VOTE_DELAY_MAX", 25, minimum=0, maximum=300)
if VOTE_DELAY_MAX < VOTE_DELAY_MIN:
    raise ValueError("Настройка VOTE_DELAY_MAX не может быть меньше VOTE_DELAY_MIN")
MMOTOP_URL = os.getenv("MMOTOP_URL", "https://all.mmotop.ru").strip().rstrip("/")
if not MMOTOP_URL.startswith(("http://", "https://")):
    raise ValueError("Настройка MMOTOP_URL должна начинаться с http:// или https://")
SERVER_ID = os.getenv("SERVER_ID", "29150")
MMOTOP_SERVER_NAME = os.getenv('MMOTOP_SERVER_NAME', 'Fw-rebirth.com — Titanum').strip()
VOTE_UNCONFIRMED_GUARD_HOURS = _env_int('VOTE_UNCONFIRMED_GUARD_HOURS', 24, minimum=24, maximum=168)
PROXY_SEARCH_MAX_CHECKS = _env_int('PROXY_SEARCH_MAX_CHECKS', 40, minimum=1, maximum=300)
PROXY_SEARCH_TIMEOUT = _env_int('PROXY_SEARCH_TIMEOUT', 60, minimum=5, maximum=300)
PROXY_PREPARE_TIMEOUT = _env_int('PROXY_PREPARE_TIMEOUT', 600, minimum=10, maximum=600)
PROXY_POOL_TARGET = _env_int('PROXY_POOL_TARGET', 200, minimum=5, maximum=1000)
PROXY_READY_MAX_AGE_MINUTES = _env_int('PROXY_READY_MAX_AGE_MINUTES', 30, minimum=5, maximum=120)
GOLOGIN_API_KEY = os.getenv("GOLOGIN_API_KEY", "")
DB_ENCRYPTION_KEY = os.getenv("DB_ENCRYPTION_KEY", "")

# Persistent Chromium profiles configuration
PROFILES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "chromium_profiles")
USE_PERSISTENT_PROFILES = _env_bool("USE_PERSISTENT_PROFILES", True)

MAX_CONCURRENT_VOTES = _env_int("MAX_CONCURRENT_VOTES", 1, minimum=1, maximum=20)
PROXY_STRICT_SUBNET_24 = _env_bool("PROXY_STRICT_SUBNET_24", True)
PROXY_IP_COOLDOWN_HOURS = _env_int("PROXY_IP_COOLDOWN_HOURS", 24, minimum=24, maximum=168)
VOTE_REJECT_AFTER_HOURS = _env_int("VOTE_REJECT_AFTER_HOURS", 36, minimum=24, maximum=168)
PROXY_PREPARE_LIMIT = _env_int('PROXY_PREPARE_LIMIT', 500, minimum=20, maximum=2000)
BLOCK_IMAGES = _env_bool("BLOCK_IMAGES", False)
WAIT_FOR_PROXY_UNTIL_FOUND = _env_bool("WAIT_FOR_PROXY_UNTIL_FOUND", True)
PROXY_RETRY_PAUSE_SECONDS = _env_int("PROXY_RETRY_PAUSE_SECONDS", 15, minimum=1, maximum=300)
PROXY_WAIT_MAX_ROUNDS = _env_int("PROXY_WAIT_MAX_ROUNDS", 0, minimum=0, maximum=1000)
PROXY_WAIT_TIMEOUT_SECONDS = _env_int("PROXY_WAIT_TIMEOUT_SECONDS", 120, minimum=10, maximum=1800)
MAX_DAILY_FAIL_ATTEMPTS = _env_int("MAX_DAILY_FAIL_ATTEMPTS", 20, minimum=1, maximum=100)
PROXY_MAX_LATENCY_MS = _env_int("PROXY_MAX_LATENCY_MS", 5500, minimum=1000, maximum=30000)
PROXY_VERIFY_MMOTOP = _env_bool("PROXY_VERIFY_MMOTOP", True)
LOG_MAX_MB = _env_int('LOG_MAX_MB', 10, minimum=1, maximum=100)

# Отключение лимита повторного использования внешнего IP (для тестирования через HTTP-прокси)
IGNORE_IP_LIMIT = _env_bool("IGNORE_IP_LIMIT", False)
LOG_BACKUP_COUNT = _env_int('LOG_BACKUP_COUNT', 5, minimum=1, maximum=30)
BOT_HEARTBEAT_INTERVAL = _env_int('BOT_HEARTBEAT_INTERVAL', 10, minimum=2, maximum=30)
BOT_HEARTBEAT_TIMEOUT = _env_int('BOT_HEARTBEAT_TIMEOUT', 180, minimum=60, maximum=900)
BOT_STARTUP_TIMEOUT = _env_int('BOT_STARTUP_TIMEOUT', 300, minimum=60, maximum=1800)
BOT_OPERATION_TIMEOUT = _env_int('BOT_OPERATION_TIMEOUT', 1800, minimum=300, maximum=7200)
TECH_LOG_RETENTION_DAYS = _env_int('TECH_LOG_RETENTION_DAYS', 30, minimum=7, maximum=365)
BACKUP_KEEP_DAYS = _env_int('BACKUP_KEEP_DAYS', 14, minimum=7, maximum=90)
BACKUP_DIR = os.getenv('BACKUP_DIR', str(Path(__file__).parent / 'backups'))
KEY_BACKUP_DIR = os.getenv('KEY_BACKUP_DIR', str(Path.home() / '.mmovote-key-backups'))
SUBSCRIPTION_REMINDER_DAYS = _env_int('SUBSCRIPTION_REMINDER_DAYS', 3, minimum=1, maximum=14)
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.6-flash").strip()
if not re.fullmatch(r"[a-zA-Z0-9._-]+", GEMINI_MODEL):
    raise ValueError("Настройка GEMINI_MODEL содержит недопустимые символы")

# Guild Telegram posting settings
_guild_chat_env = os.getenv("GUILD_CHAT_ID", "").strip()
GUILD_CHAT_ID = _env_int("GUILD_CHAT_ID", 0) if _guild_chat_env else None

_guild_thread_env = os.getenv("GUILD_THREAD_ID", "").strip()
GUILD_THREAD_ID = _env_int("GUILD_THREAD_ID", 0, minimum=0) if _guild_thread_env else None
