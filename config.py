"""MMOVote Configuration — loaded from .env with overrides"""
import os
from pathlib import Path
from dotenv import load_dotenv

# Load .env from the project directory
_env_path = Path(__file__).parent / ".env"
load_dotenv(_env_path)

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_IDS = [int(x.strip()) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()]
ADMIN_CONTACT_URL = os.getenv("ADMIN_CONTACT_URL", "").strip()
API_ID_ENV = os.getenv("API_ID")
API_ID = int(API_ID_ENV.strip()) if API_ID_ENV and API_ID_ENV.strip() else None
API_HASH = os.getenv("API_HASH", "").strip() or None
GITHUB_REPO = os.getenv("GITHUB_REPO", "")
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "")
PROXY_FILE = os.getenv("PROXY_FILE", "proxies.txt")
USE_PROXY = os.getenv("USE_PROXY", "True").lower() in ("true", "1", "yes")
DATABASE = os.getenv("DATABASE", "mmovote.db")
CHROMIUM_PATH = os.getenv("CHROMIUM_PATH", "")
HEADLESS = os.getenv("HEADLESS", "False").lower() in ("true", "1", "yes")
SELENIUM_TIMEOUT = int(os.getenv("SELENIUM_TIMEOUT", "30"))
VOTE_DELAY_MIN = int(os.getenv("VOTE_DELAY_MIN", "2"))
VOTE_DELAY_MAX = int(os.getenv("VOTE_DELAY_MAX", "5"))
MMOTOP_URL = os.getenv("MMOTOP_URL", "https://all.mmotop.ru")
SERVER_ID = os.getenv("SERVER_ID", "29150")
GOLOGIN_API_KEY = os.getenv("GOLOGIN_API_KEY", "")
DB_ENCRYPTION_KEY = os.getenv("DB_ENCRYPTION_KEY", "")

# Persistent Chromium profiles configuration
PROFILES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "chromium_profiles")
USE_PERSISTENT_PROFILES = os.getenv("USE_PERSISTENT_PROFILES", "True").lower() in ("true", "1", "yes")

MAX_CONCURRENT_VOTES = int(os.getenv("MAX_CONCURRENT_VOTES", "1"))
