"""MMOVote Configuration — loaded from .env with overrides"""
import os
from pathlib import Path
from dotenv import load_dotenv

# Load .env from the project directory
_env_path = Path(__file__).parent / ".env"
load_dotenv(_env_path)

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_IDS = [int(x.strip()) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()]
API_ID = int(os.getenv("API_ID", "6"))
API_HASH = os.getenv("API_HASH", "eb06d4abfb49dc3eeb1aeb98ae0f581e")
GITHUB_REPO = os.getenv("GITHUB_REPO", "https://github.com/hungrymenq/mmovote.git")
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "")
PROXY_FILE = os.getenv("PROXY_FILE", "proxies.txt")
USE_PROXY = os.getenv("USE_PROXY", "True").lower() in ("true", "1", "yes")
DATABASE = os.getenv("DATABASE", "mmovote.db")
CHROMIUM_PATH = os.getenv("CHROMIUM_PATH", "")
HEADLESS = os.getenv("HEADLESS", "False").lower() in ("true", "1", "yes")
SELENIUM_TIMEOUT = int(os.getenv("SELENIUM_TIMEOUT", "30"))
VOTE_DELAY_MIN = int(os.getenv("VOTE_DELAY_MIN", "45"))
VOTE_DELAY_MAX = int(os.getenv("VOTE_DELAY_MAX", "90"))
MMOTOP_URL = os.getenv("MMOTOP_URL", "https://all.mmotop.ru")
SERVER_ID = os.getenv("SERVER_ID", "29150")
