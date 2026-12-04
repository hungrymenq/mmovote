"""
Vote Engine — Core automation for all.mmotop.ru

Handles:
- Login with email/password
- QapTcha jQuery slider (drag right)
- Cloudflare Turnstile checkbox (click when present)
- Pause when the site requires manual verification
- Fill nickname, submit vote
- Screenshot proof
- Logout
"""
import os
import time
import random
import logging
import re
import hashlib
import json
import tempfile
import threading
from datetime import datetime, time as dt_time, timedelta
from typing import Optional

from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import TimeoutException, NoSuchElementException

import config
from db.models import add_log, get_now
from services.login_guard import VOTE_FORM_BLOCKED, VOTE_FORM_STOPS, VOTE_MANUAL_CHECK_REQUIRED, VOTE_RESPONSE_UNKNOWN
from utils.account_errors import account_error_status


logger = logging.getLogger("mmovote.engine")

SCREENSHOTS_DIR = "screenshots"


def parse_next_vote_allowed(feedback: str, now: Optional[datetime] = None) -> Optional[str]:
    """Извлекает время следующего голосования только из явного сообщения сайта об ожидании."""
    text = " ".join((feedback or "").casefold().split())
    if not text:
        return None
    base = now or get_now()
    marker = "вы сможете проголосовать через"
    if marker in text:
        tail = text.split(marker, 1)[1].strip()
        hms = re.search(r"\b(\d{1,2}):(\d{2})(?::(\d{2}))?\b", tail)
        if hms:
            hours = int(hms.group(1))
            minutes = int(hms.group(2))
            seconds = int(hms.group(3) or 0)
            delta = timedelta(hours=hours, minutes=minutes, seconds=seconds)
            if delta > timedelta(0):
                return (base + delta).isoformat()
        days = sum(int(m.group(1)) for m in re.finditer(r"(\d+)\s*(?:дн(?:я|ей)?|д\.|сут(?:ок|ки)?)", tail))
        hours = sum(int(m.group(1)) for m in re.finditer(r"(\d+)\s*(?:ч(?:\.|ас(?:а|ов)?)?)\b", tail))
        minutes = sum(int(m.group(1)) for m in re.finditer(r"(\d+)\s*(?:м(?:\.|ин(?:ут(?:у|ы)?)?)?)\b", tail))
        seconds = sum(int(m.group(1)) for m in re.finditer(r"(\d+)\s*(?:с(?:\.|ек(?:унд(?:у|ы)?)?)?)\b", tail))
        delta = timedelta(days=days, hours=hours, minutes=minutes, seconds=seconds)
        if delta > timedelta(0):
            return (base + delta).isoformat()
        if "меньше минуты" in tail or "несколько секунд" in tail:
            return (base + timedelta(minutes=1)).isoformat()
        return datetime.combine(base.date() + timedelta(days=1), dt_time.min).isoformat()

    if "вы уже голосовали сегодня" in text and "если вы уже голосовали сегодня" not in text:
        return datetime.combine(base.date() + timedelta(days=1), dt_time.min).isoformat()
    return None


class VoteEngine:
    """Manages the voting process for one account at a time"""

    _browser_slots = threading.BoundedSemaphore(config.MAX_CONCURRENT_VOTES)
    _registry_lock = threading.RLock()

    def __init__(self, server_id: str = ""):
        self.driver = None
        self._service = None
        self.server_id = str(server_id or config.SERVER_ID)
        self.server_url = f"{config.MMOTOP_URL}/servers/{self.server_id}/votes/new"
        self.login_url = f"{config.MMOTOP_URL}/users/sign_in"
        self.last_login_error = ""
        self.last_navigation_error = ""
        self.last_turnstile_error = ""
        self.last_stage = "created"
        self.exit_ip = ""
        self._ext_dir = None
        self._browser_slot_path = ""
        self._browser_semaphore_acquired = False
        self._registered_driver_pid = None
        self.before_submit = None
        self._submit_started = False

    def _set_stage(self, stage: str):
        self.last_stage = stage
        logger.info(f'Этап голосования: {stage}')

    def set_server_id(self, server_id: str = ""):
        self.server_id = str(server_id or config.SERVER_ID)
        self.server_url = f"{config.MMOTOP_URL}/servers/{self.server_id}/votes/new"

    def _check_mmotop_ban(self) -> bool:
        """Checks if the account is banned on MMOTOP by looking for the ban alert text"""
        try:
            source = (self.driver.page_source or "").lower()
            if "ваш аккаунт забанен" in source or ("создать тикет" in source and "забанен" in source):
                return True
        except Exception:
            pass
        return False

    def _should_mark_proxy_failed(self, error: str) -> bool:
        if account_error_status(error):
            return False
        lower = (error or "").lower()
        network_markers = (
            "proxy",
            "прокси",
            "turnstile",
            "cloudflare",
            "ошибка сети",
            "connection reset",
            "connection refused",
            "connection aborted",
            "timed out",
            "timeout",
            "err_proxy",
            "err_tunnel",
            "err_connection",
            "err_ssl",
            "err_cert",
            "ssl-сертифик",
            "502 bad gateway",
            "503 service",
            "504 gateway",
        )
        browser_only_markers = (
            "host='localhost'", 'host="localhost"', '127.0.0.1',
            "session not created",
            "session deleted", "chrome not reachable", "renderer",
            "chrome failed to start",
            "tab crashed",
            "no such window",
            "invalid session",
            "user data directory is already in use",
        )
        if any(marker in lower for marker in browser_only_markers):
            return False
        return any(marker in lower for marker in network_markers)

    def _parse_proxy_for_chromium(self, proxy: str) -> dict:
        from utils.proxy import parse_proxy

        parsed = parse_proxy(proxy)
        if not parsed:
            raise ValueError("Invalid proxy format")
        return {
            "scheme": parsed["type"],
            "host": parsed["host"],
            "port": int(parsed["port"]),
            "user": parsed.get("user", ""),
            "password": parsed.get("pass_", ""),
            "proxy": parsed["str"],
        }

    @classmethod
    def _process_registry_path(cls) -> str:
        return os.path.join(tempfile.gettempdir(), "mmovote_chrome_processes.json")

    @classmethod
    def _read_process_registry(cls) -> dict:
        path = cls._process_registry_path()
        try:
            with open(path, "r", encoding="utf-8") as file:
                data = json.load(file)
            return data if isinstance(data, dict) else {}
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return {}

    @classmethod
    def _write_process_registry(cls, data: dict) -> None:
        path = cls._process_registry_path()
        if not data:
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
            except OSError as error:
                logger.warning(f'Не удалось удалить пустой реестр Chromium: {error}')
            return
        temp_path = f"{path}.{os.getpid()}.tmp"
        try:
            with open(temp_path, "w", encoding="utf-8") as file:
                json.dump(data, file, ensure_ascii=False)
            os.replace(temp_path, path)
        except OSError as error:
            logger.warning(f'Не удалось сохранить реестр Chromium: {error}')
            try:
                os.unlink(temp_path)
            except OSError:
                pass

    @staticmethod
    def _same_process(process, created_at) -> bool:
        try:
            return abs(float(process.create_time()) - float(created_at)) < 1.0
        except (TypeError, ValueError, OSError):
            return False

    def _register_owned_processes(self) -> None:
        """Запомнить только процессы текущего ChromeDriver для аварийной очистки."""
        service_process = getattr(self._service, "process", None)
        driver_pid = getattr(service_process, "pid", None)
        if not driver_pid:
            return
        try:
            import psutil

            parent = psutil.Process(driver_pid)
            processes = [parent] + parent.children(recursive=True)
            owner = psutil.Process(os.getpid())
            entry = {
                "owner_pid": os.getpid(),
                "owner_created_at": owner.create_time(),
                "processes": [
                    {"pid": process.pid, "created_at": process.create_time()}
                    for process in processes
                ],
            }
            with self._registry_lock:
                registry = self._read_process_registry()
                registry[str(driver_pid)] = entry
                self._write_process_registry(registry)
            self._registered_driver_pid = driver_pid
        except Exception as error:
            logger.debug(f'Не удалось зарегистрировать процессы Chromium: {error}')

    def _unregister_owned_processes(self) -> None:
        driver_pid = self._registered_driver_pid
        if not driver_pid:
            return
        try:
            with self._registry_lock:
                registry = self._read_process_registry()
                registry.pop(str(driver_pid), None)
                self._write_process_registry(registry)
        except Exception as error:
            logger.debug(f'Не удалось обновить реестр процессов Chromium: {error}')
        finally:
            self._registered_driver_pid = None

    @classmethod
    def cleanup_registered_orphans(cls, include_current_owner: bool = False) -> int:
        """Удалить зарегистрированные Chrome-процессы умершего или текущего MMOVote."""
        try:
            import psutil
        except ImportError:
            return 0

        cleaned = 0
        retained = {}
        with cls._registry_lock:
            registry = cls._read_process_registry()
            for driver_pid, entry in registry.items():
                owner_alive = False
                try:
                    owner = psutil.Process(int(entry.get("owner_pid", 0)))
                    owner_alive = cls._same_process(owner, entry.get("owner_created_at"))
                except Exception:
                    owner_alive = False
                if owner_alive and not (
                    include_current_owner and int(entry.get("owner_pid", 0)) == os.getpid()
                ):
                    retained[driver_pid] = entry
                    continue

                candidates = []
                for item in reversed(entry.get("processes", [])):
                    try:
                        process = psutil.Process(int(item["pid"]))
                        if not cls._same_process(process, item.get("created_at")):
                            continue
                        command = " ".join(process.cmdline()).casefold()
                        name = process.name().casefold()
                        if not any(marker in f"{name} {command}" for marker in (
                            "chromedriver", "chrome.exe", "chromium", "chrome --",
                        )):
                            continue
                        process.terminate()
                        candidates.append(process)
                    except Exception:
                        continue
                if candidates:
                    _gone, alive = psutil.wait_procs(candidates, timeout=2)
                    for process in alive:
                        try:
                            process.kill()
                        except Exception:
                            pass
                    cleaned += len(candidates)
            cls._write_process_registry(retained)
        if cleaned:
            logger.warning(f'Очищено зарегистрированных процессов Chromium MMOVote: {cleaned}')
        return cleaned

    def _acquire_browser_slot(self) -> None:
        """Применить общий лимит Chromium ко всем операциям и процессам бота."""
        if self._browser_semaphore_acquired:
            return
        timeout = max(5, min(int(config.SELENIUM_TIMEOUT), 120))
        if not self._browser_slots.acquire(timeout=timeout):
            raise RuntimeError("лимит Chromium занят другой операцией MMOVote")
        self._browser_semaphore_acquired = True

        deadline = time.monotonic() + timeout
        slot_count = max(1, int(config.MAX_CONCURRENT_VOTES))
        while time.monotonic() < deadline:
            for index in range(slot_count):
                path = os.path.join(tempfile.gettempdir(), f"mmovote_browser_{index}.lock")
                try:
                    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                    try:
                        os.write(fd, str(os.getpid()).encode("ascii"))
                    finally:
                        os.close(fd)
                    self._browser_slot_path = path
                    return
                except FileExistsError:
                    stale = False
                    try:
                        import psutil

                        with open(path, "r", encoding="ascii") as file:
                            owner_text = file.read().strip()
                        stale = not (owner_text.isdigit() and psutil.pid_exists(int(owner_text)))
                    except Exception:
                        stale = True
                    if stale:
                        try:
                            os.unlink(path)
                        except OSError:
                            pass
            time.sleep(0.2)

        self._release_browser_slot()
        raise RuntimeError("лимит Chromium занят другой операцией MMOVote")

    def _release_browser_slot(self) -> None:
        path = self._browser_slot_path
        self._browser_slot_path = ""
        if path:
            try:
                with open(path, "r", encoding="ascii") as file:
                    owner_text = file.read().strip()
                if owner_text == str(os.getpid()):
                    os.unlink(path)
            except FileNotFoundError:
                pass
            except OSError as error:
                logger.debug(f'Не удалось освободить слот Chromium: {error}')
        if self._browser_semaphore_acquired:
            self._browser_semaphore_acquired = False
            self._browser_slots.release()

    def _registered_process_objects(self) -> list:
        """Получить процессы текущего драйвера, включая уже потерявших родителя."""
        try:
            import psutil
        except ImportError:
            return []

        result = {}
        service_process = getattr(self._service, "process", None)
        driver_pid = getattr(service_process, "pid", None) or self._registered_driver_pid
        if driver_pid:
            try:
                parent = psutil.Process(driver_pid)
                for process in parent.children(recursive=True) + [parent]:
                    result[process.pid] = process
            except Exception:
                pass
        if self._registered_driver_pid:
            with self._registry_lock:
                entry = self._read_process_registry().get(str(self._registered_driver_pid), {})
            for item in entry.get("processes", []):
                try:
                    process = psutil.Process(int(item["pid"]))
                    if self._same_process(process, item.get("created_at")):
                        result[process.pid] = process
                except Exception:
                    pass
        return list(result.values())

    def _terminate_owned_processes(self) -> None:
        """Точечно завершить оставшиеся процессы только этого экземпляра."""
        try:
            import psutil

            processes = self._registered_process_objects()
            for process in processes:
                try:
                    if process.is_running():
                        process.terminate()
                except Exception:
                    pass
            if processes:
                _gone, alive = psutil.wait_procs(processes, timeout=2)
                for process in alive:
                    try:
                        process.kill()
                    except Exception:
                        pass
        except Exception as error:
            logger.debug(f'Точечная очистка Chromium не удалась: {error}')

    def _cleanup_extension_dir(self) -> None:
        if self._ext_dir and os.path.exists(self._ext_dir):
            try:
                import shutil

                shutil.rmtree(self._ext_dir)
                logger.info(f'Удалено временное расширение прокси: {self._ext_dir}')
            except Exception as error:
                logger.warning(f'Не удалось удалить временное расширение {self._ext_dir}: {error}')
        self._ext_dir = None

    def _create_driver(self, proxy: str = "", email: str = "",
                       use_persistent_profile: Optional[bool] = None):
        """Create a stealth browser instance using standard webdriver.Chrome (no SeleniumBase — Termux ARM64 incompatible)"""
        self._set_stage("driver_start")
        from selenium import webdriver
        from selenium.webdriver.chrome.options import Options
        from selenium.webdriver.chrome.service import Service

        termux_chrome = "/data/data/com.termux/files/usr/bin/chromium"
        termux_chrome_alt = "/data/data/com.termux/files/usr/bin/chromium-browser"
        termux_driver = "/data/data/com.termux/files/usr/bin/chromedriver"

        if not os.path.exists(termux_chrome) and os.path.exists(termux_chrome_alt):
            termux_chrome = termux_chrome_alt

        # Linux/Docker path fallbacks
        if not os.path.exists(termux_chrome):
            for path in ("/usr/bin/chromium", "/usr/bin/chromium-browser"):
                if os.path.exists(path):
                    termux_chrome = path
                    break

        if not os.path.exists(termux_driver):
            for path in ("/usr/bin/chromedriver", "/usr/lib/chromium/chromedriver"):
                if os.path.exists(path):
                    termux_driver = path
                    break

        chrome_options = Options()
        chrome_options.page_load_strategy = 'eager'

        # MUST use headless=new — X11 doesn't work on Termux Chromium 148 ARM64
        if config.HEADLESS:
            chrome_options.add_argument("--headless=new")
        chrome_options.add_argument("--no-sandbox")
        chrome_options.add_argument("--disable-gpu")
        chrome_options.add_argument("--disable-dev-shm-usage")
        chrome_options.add_argument("--no-first-run")
        chrome_options.add_argument("--no-default-browser-check")
        chrome_options.add_argument("--window-size=1920,1080")
        chrome_options.add_argument(
            "--user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
        )
        
        # Memory and process optimizations to prevent OOM crashes inside Docker
        # JS heap ограничен 512 MB (достаточно для Turnstile и тяжелых скриптов)
        chrome_options.add_argument("--js-flags=--max-old-space-size=512")
        if not (proxy and "@" in proxy):
            chrome_options.add_argument("--disable-extensions")
        chrome_options.add_argument("--disable-default-apps")
        chrome_options.add_argument("--disable-background-networking")
        chrome_options.add_argument("--disable-sync")
        chrome_options.add_argument("--disable-renderer-backgrounding")
        chrome_options.add_argument("--disable-background-timer-throttling")
        chrome_options.add_argument("--disable-backgrounding-occluded-windows")
        chrome_options.add_argument("--disable-ipc-flooding-protection")
        chrome_options.add_argument("--disable-breakpad")
        chrome_options.add_argument("--mute-audio")
        chrome_options.add_argument("--disable-software-rasterizer")
        chrome_options.add_argument("--disable-dev-tools")
        # Снижаем потребление RAM: отключаем кэш на диске внутри Docker
        chrome_options.add_argument("--disk-cache-size=0")
        chrome_options.add_argument("--media-cache-size=0")

        # Disable password manager and autofill completely
        chrome_options.add_argument("--disable-features=SignonRules,PasswordGeneration,PasswordLeakDetection,PasswordManagerHint,AutofillServerCommunication")
        
        prefs = {
            "credentials_enable_service": False,
            "profile.password_manager_enabled": False,
            "profile.password_manager_leak_detection": False,
            "profile.default_content_setting_values.notifications": 2,
            "autofill.profile_enabled": False,
            "autofill.credit_card_enabled": False,
            "profile.managed_default_content_settings.images": 2
        }
        chrome_options.add_experimental_option("prefs", prefs)

        # Stealth: hide automation from Cloudflare
        chrome_options.add_argument("--disable-blink-features=AutomationControlled")
        chrome_options.add_experimental_option("excludeSwitches", ["enable-automation"])
        chrome_options.add_experimental_option("useAutomationExtension", False)

        # Lang / locale
        chrome_options.add_argument("--lang=ru")
        chrome_options.add_argument("--accept-lang=ru-RU,ru;q=0.9,en-US;q=0.8")

        # Persistent profile directory if enabled
        if use_persistent_profile is None:
            use_persistent_profile = config.USE_PERSISTENT_PROFILES
        if use_persistent_profile and email:
            safe = email.replace("@", "_at_").replace(".", "_")
            user_data_dir = os.path.join(config.PROFILES_DIR, safe)
            os.makedirs(user_data_dir, exist_ok=True)
            chrome_options.add_argument(f"--user-data-dir={user_data_dir}")
            logger.info(f'Постоянный профиль Chromium для {email} в {user_data_dir}')

        # Proxy handling
        if proxy and "@" in proxy:
            # Authenticated proxy — inject MV3 extension for auto-auth
            try:
                import uuid
                ext_id = uuid.uuid4().hex[:8]
                ext_dir = os.path.abspath(os.path.join("downloaded_files", f"proxy_auth_ext_{ext_id}"))
                self._ext_dir = ext_dir
                os.makedirs(ext_dir, exist_ok=True)

                proxy_data = self._parse_proxy_for_chromium(proxy)
                proxy_scheme = proxy_data["scheme"]
                proxy_user = proxy_data["user"]
                proxy_pass = proxy_data["password"]
                proxy_host = proxy_data["host"]
                proxy_port = proxy_data["port"]

                manifest = {
                    "version": "1.0.0",
                    "manifest_version": 3,
                    "name": "Proxy Auth",
                    "permissions": ["proxy", "webRequest", "webRequestAuthProvider"],
                    "host_permissions": ["<all_urls>"],
                    "background": {"service_worker": "background.js"},
                }
                with open(os.path.join(ext_dir, "manifest.json"), "w", encoding="utf-8") as f:
                    json.dump(manifest, f, ensure_ascii=False)

                # json.dumps корректно экранирует кавычки, обратные слеши и
                # управляющие символы в логине/пароле прокси. Простая подстановка
                # ломала background.js для части прокси с особыми паролями.
                js_scheme = json.dumps(proxy_scheme)
                js_host = json.dumps(proxy_host)
                js_user = json.dumps(proxy_user)
                js_password = json.dumps(proxy_pass)

                bg_js = (
                    'var config = {\n'
                    '    mode: "fixed_servers",\n'
                    '    rules: {\n'
                    '        singleProxy: {\n'
                    f'            scheme: {js_scheme},\n'
                    f'            host: {js_host},\n'
                    f'            port: {int(proxy_port)}\n'
                    '        }\n'
                    '    }\n'
                    '};\n'
                    'chrome.proxy.settings.set({value: config, scope: "regular"}, function() {});\n'
                    'chrome.webRequest.onAuthRequired.addListener(\n'
                    '    function(details, callbackFn) {\n'
                    '        callbackFn({\n'
                    '            authCredentials: {\n'
                    f'                username: {js_user},\n'
                    f'                password: {js_password}\n'
                    '            }\n'
                    '        });\n'
                    '    },\n'
                    '    {urls: ["<all_urls>"]},\n'
                    '    ["asyncBlocking"]\n'
                    ');\n'
                )
                with open(os.path.join(ext_dir, "background.js"), "w", encoding="utf-8") as f:
                    f.write(bg_js)

                chrome_options.add_argument(f"--load-extension={ext_dir}")
                logger.info(f'Расширение авторизации прокси добавлено в {ext_dir}')
            except Exception as ext_ex:
                logger.warning(f'Не удалось создать расширение авторизации прокси: {ext_ex}')
                # Fallback: use proxy-server with auth in URL (won't auto-auth but may prompt)
                chrome_options.add_argument(f"--proxy-server={proxy}")
        elif proxy:
            chrome_options.add_argument(f"--proxy-server={proxy}")

        # Set binary location
        if os.path.exists(termux_chrome):
            logger.info(f'Системный Chromium: {termux_chrome}')
            chrome_options.binary_location = termux_chrome
        elif config.CHROMIUM_PATH:
            chrome_options.binary_location = config.CHROMIUM_PATH

        # Слот берётся непосредственно перед запуском процесса. Поэтому ручная
        # проверка, фон, скриншот и голосование используют один общий лимит.
        self._acquire_browser_slot()
        try:
            if os.path.exists(termux_driver):
                logger.info(f'Системный ChromeDriver: {termux_driver}')
                service = Service(executable_path=termux_driver)
            else:
                service = Service()
            # Сохраняем Service ДО webdriver.Chrome: конструктор может успеть
            # запустить ChromeDriver и упасть до создания объекта driver.
            self._service = service
            driver = webdriver.Chrome(service=service, options=chrome_options)
            self.driver = driver
            self._service = getattr(driver, "service", service)
            self._register_owned_processes()
        except Exception:
            self._register_owned_processes()
            self._terminate_owned_processes()
            self._unregister_owned_processes()
            self.driver = None
            self._service = None
            self._cleanup_extension_dir()
            self._release_browser_slot()
            raise

        # Stealth CDP — disable navigator.webdriver
        try:
            driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {
                "source": (
                    "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
                    "Object.defineProperty(navigator, 'plugins', {get: () => [1,2,3,4,5]});"
                    "Object.defineProperty(navigator, 'languages', {get: () => ['ru-RU', 'ru']});"
                )
            })
        except Exception as cdpe:
            logger.warning(f'Не удалось настроить CDP, можно продолжить: {cdpe}')

        # 1.1 — explicit timeouts: page load config.SELENIUM_TIMEOUT, scripts 30s
        try:
            driver.set_page_load_timeout(config.SELENIUM_TIMEOUT)
            driver.set_script_timeout(30)
        except Exception as te:
            logger.warning(f'Не удалось задать таймауты, можно продолжить: {te}')

        driver.set_window_size(1920, 1080)
        self._set_stage("driver_ready")
        return driver

    @staticmethod
    def _is_persistent_profile_error(error: Exception) -> bool:
        """Распознать сбой запуска Chromium, связанный с постоянным профилем."""
        text = str(error).lower()
        return any(marker in text for marker in (
            "user data directory is already in use",
            "user-data-dir",
            "profile appears to be in use",
            "profile error",
        ))

    def _safe_get(self, url, max_retries=3, delay_base=2):
        """Navigate to a URL with retries on network/502/503/504/Cloudflare block/SSL errors"""
        self.last_navigation_error = ""
        for attempt in range(max_retries):
            # 1.2 — check cancellation at the start of every retry iteration
            if getattr(self, "_is_cancelled", None) and self._is_cancelled():
                logger.info(f'Загрузка отменена пользователем перед попыткой {attempt + 1}')
                return False
            try:
                logger.info(f'Переход на {url} (попытка {attempt + 1}/{max_retries})...')
                self.driver.get(url)
                self._random_delay(delay_base, delay_base + 2)
                
                # Check for temporary server errors
                title = (self.driver.title or "").lower()
                source = (self.driver.page_source or "").lower()
                current_url = ""
                try:
                    current_url = (self.driver.current_url or "").lower()
                except Exception:
                    pass
                
                # Check for Chromium SSL certificate errors (e.g. net::ERR_CERT_AUTHORITY_INVALID)
                is_ssl_error = False
                ssl_details = ""
                for marker in ("подключение не защищено", "ошибка конфиденциальности", "privacy error", "не защищено", "err_cert_"):
                    if marker in title:
                        is_ssl_error = True
                        ssl_details = f"title: {title}"
                        break
                if not is_ssl_error:
                    for marker in ("err_cert_", "err_ssl_", "err_connection_encrypted", "net::err_cert"):
                        if marker in source:
                            is_ssl_error = True
                            ssl_details = "page source markers"
                            break
                if not is_ssl_error and "chrome-error://" in current_url:
                    is_ssl_error = True
                    ssl_details = f"chrome error url: {current_url}"

                if is_ssl_error:
                    self.last_navigation_error = "ssl_certificate_error"
                    logger.error(f'Chromium обнаружил ошибку сертификата ({ssl_details}); загрузка остановлена.')
                    return False

                is_error = False
                if "502 bad gateway" in title or "502 bad gateway" in source:
                    is_error = True
                    logger.warning('Обнаружена ошибка шлюза 502!')
                elif "503 service" in title or "503 service" in source:
                    is_error = True
                    logger.warning('Сервис недоступен, код 503!')
                elif "504 gateway" in title or "504 gateway" in source:
                    is_error = True
                    logger.warning('Таймаут шлюза, код 504!')
                elif "error 52" in title or "error 52" in source:
                    is_error = True
                    logger.warning('Серверная ошибка Cloudflare 5xx!')
                
                if not is_error:
                    return True
                
            except Exception as e:
                err_name = e.__class__.__name__
                err_msg = str(e)
                logger.warning(f'Ошибка загрузки страницы {url} на попытке {attempt + 1}: {e}')
                
                # Check for SSL exception
                err_msg_lower = err_msg.lower()
                is_ssl_ex = False
                for marker in ("err_cert_", "err_ssl_", "ssl_error", "certificate_error", "certificate authority invalid", "net::err_cert"):
                    if marker in err_msg_lower or marker in err_name.lower():
                        is_ssl_ex = True
                        break
                
                if is_ssl_ex:
                    self.last_navigation_error = "ssl_certificate_error"
                    logger.error(f'Ошибка SSL-сертификата: {e}. Загрузка остановлена.')
                    return False

                # Признаки мертвого драйвера / разорванного соединения
                is_dead_driver = (
                    "InvalidSessionIdException" in err_name
                    or "NoSuchWindowException" in err_name
                    or "MaxRetryError" in err_name
                    or "ConnectionRefusedError" in err_name
                    or "ConnectionRefused" in err_name
                    or "connection refused" in err_msg.lower()
                    or "invalid session id" in err_msg.lower()
                    or "no such session" in err_msg.lower()
                )
                if is_dead_driver:
                    logger.error('Сессия драйвера завершена; загрузка остановлена.')
                    return False
            
            sleep_time = delay_base * (2 ** attempt) + random.uniform(0.5, 1.5)
            logger.info(f'Повтор загрузки через {sleep_time:.1f} секунд…')
            time.sleep(sleep_time)
            
        return False

    def _random_delay(self, min_s: float = 1.0, max_s: float = 3.0):
        """Human-like random delay"""
        time.sleep(random.uniform(min_s, max_s))

    def _human_check_unresolved(self) -> bool:
        """Возвращает True, если на странице осталась НЕрешённая проверка."""
        # QapTcha: слайдер решён, если hidden-поле содержит токен
        try:
            qaptcha_sliders = [
                el for el in self.driver.find_elements(By.CSS_SELECTOR, ".QapTcha .Slider, .Slider")
                if hasattr(el, "is_displayed") and el.is_displayed()
            ]
            if qaptcha_sliders:
                try:
                    hidden = self.driver.find_element(By.CSS_SELECTOR, ".QapTcha input[type='hidden']")
                    if not (hidden.get_attribute("value") or "").strip():
                        return True
                except NoSuchElementException:
                    return True
        except Exception:
            pass

        # Turnstile / reCAPTCHA: решён, если появился токен
        try:
            has_widget = any(
                hasattr(el, "is_displayed") and el.is_displayed()
                for el in self.driver.find_elements(
                    By.CSS_SELECTOR,
                    ".cf-turnstile, iframe[src*='challenges.cloudflare.com'], "
                    "iframe[src*='turnstile'], iframe[src*='recaptcha']"
                )
            )
            if has_widget:
                try:
                    token = self.driver.execute_script(
                        "return (document.getElementsByName('cf-turnstile-response')[0] || {}).value || "
                        "(document.getElementsByName('g-recaptcha-response')[0] || {}).value || '';"
                    )
                    if not (token or "").strip():
                        return True
                except Exception:
                    return True
        except Exception:
            pass

        return False

    def _solve_qaptcha(self) -> bool:
        """Решение QapTcha-слайдера через JavaScript MouseEvent (3 попытки)."""
        for attempt in range(3):
            try:
                if attempt > 0:
                    logger.info(f'Повтор решения QapTcha (попытка {attempt + 1}/3)…')
                    try:
                        self.driver.execute_script("location.reload(true);")
                    except Exception:
                        self.driver.refresh()
                    self._random_delay(3, 5)

                if getattr(self, "_is_cancelled", None) and self._is_cancelled():
                    logger.info('Решение QapTcha отменено пользователем')
                    return False

                try:
                    WebDriverWait(self.driver, 10).until(
                        lambda d: d.execute_script("return document.readyState") == "complete"
                    )
                except Exception:
                    pass

                slider = WebDriverWait(self.driver, 15).until(
                    EC.presence_of_element_located((By.CSS_SELECTOR, ".Slider"))
                )
                logger.info('QapTcha-слайдер найден, решаем…')

                try:
                    bg_slider = self.driver.find_element(By.CSS_SELECTOR, ".bgSlider")
                    bg_width = bg_slider.size["width"]
                    slider_width = slider.size["width"]
                except Exception:
                    bg_width = 300
                    slider_width = 50
                distance = bg_width - slider_width + 10

                self.driver.execute_script("""
                    var slider = arguments[0];
                    var distance = arguments[1];
                    var rect = slider.getBoundingClientRect();
                    var startX = rect.left + rect.width / 2;
                    var startY = rect.top + rect.height / 2;

                    var mousedown = new MouseEvent('mousedown', {
                        bubbles: true, view: window,
                        clientX: startX, clientY: startY,
                        button: 0, buttons: 1
                    });
                    Object.defineProperty(mousedown, 'which', { get: function() { return 1; } });
                    slider.dispatchEvent(mousedown);

                    var steps = 20;
                    for (var i = 1; i <= steps; i++) {
                        var x = startX + (distance * (i / steps));
                        var y = startY + (Math.random() - 0.5) * 4;
                        document.dispatchEvent(new MouseEvent('mousemove', {
                            bubbles: true, view: window,
                            clientX: x, clientY: y,
                            button: 0, buttons: 1
                        }));
                    }

                    document.dispatchEvent(new MouseEvent('mouseup', {
                        bubbles: true, view: window,
                        clientX: startX + distance, clientY: startY,
                        button: 0, buttons: 1
                    }));
                """, slider, distance)

                solved = False
                start_time = time.time()
                _poll_iter = 0
                while time.time() - start_time < 10.0:
                    _poll_iter += 1
                    if _poll_iter % 10 == 0 and getattr(self, "_is_cancelled", None) and self._is_cancelled():
                        logger.info('Опрос QapTcha отменён пользователем')
                        return False
                    try:
                        hidden = self.driver.find_element(By.CSS_SELECTOR, ".QapTcha input[type='hidden']")
                        if (hidden.get_attribute("value") or "").strip():
                            solved = True
                            break
                    except Exception:
                        pass
                    time.sleep(0.5)

                if solved:
                    logger.info('✅ QapTcha-слайдер решён')
                    self._random_delay(2.0, 3.0)
                    return True

                logger.warning(f'QapTcha не активировался на попытке {attempt + 1}')
            except TimeoutException:
                logger.error(f'QapTcha-слайдер не найден (попытка {attempt + 1}/3)')
            except Exception as e:
                logger.error(f'Ошибка QapTcha (попытка {attempt + 1}/3): {e}')

        logger.error('❌ QapTcha не решён ни за одну попытку')
        return False

    def _solve_turnstile(self) -> bool:
        """Клик по чекбоксу/контейнеру Cloudflare Turnstile и ожидание токена."""
        self.last_turnstile_error = ""
        iframe_selector = (
            "iframe[src*='challenges.cloudflare.com'], "
            "iframe[src*='turnstile'], "
            "iframe[id^='cf-chl-widget-']"
        )
        try:
            def _read_token() -> str:
                try:
                    return (self.driver.execute_script(
                        "return (document.getElementsByName('cf-turnstile-response')[0] || {}).value || "
                        "(document.getElementsByName('g-recaptcha-response')[0] || {}).value || '';"
                    ) or "").strip()
                except Exception as e:
                    logger.debug(f'Ошибка проверки токена Turnstile: {e}')
                    return ""

            if _read_token():
                logger.info('✅ Turnstile уже решён (токен присутствует)')
                return True

            iframes = self.driver.find_elements(By.CSS_SELECTOR, iframe_selector)

            turnstile_container = None
            try:
                turnstile_container = self.driver.find_element(
                    By.CSS_SELECTOR, ".cf-turnstile, [data-sitekey]"
                )
            except Exception:
                pass

            if not iframes and not turnstile_container:
                logger.info('Turnstile-виджет не найден — продолжаем')
                return True

            if not iframes and turnstile_container:
                logger.info('Turnstile-контейнер есть, iframe пока нет. Пробуем клик по контейнеру и ждём до 25 сек…')
                try:
                    self.driver.execute_script(
                        "arguments[0].scrollIntoView({block: 'center'});", turnstile_container
                    )
                    try:
                        turnstile_container.click()
                    except Exception:
                        self.driver.execute_script("arguments[0].click();", turnstile_container)
                except Exception as ce:
                    logger.debug(f'Не удалось кликнуть контейнер Turnstile: {ce}')

                deadline = time.time() + 25.0
                while time.time() < deadline:
                    if getattr(self, "_is_cancelled", None) and self._is_cancelled():
                        return False
                    if _read_token():
                        logger.info('✅ Turnstile подтверждён во время ожидания виджета')
                        self._random_delay(1.0, 2.0)
                        return True
                    iframes = self.driver.find_elements(By.CSS_SELECTOR, iframe_selector)
                    if not iframes and turnstile_container:
                        try:
                            iframes = turnstile_container.find_elements(By.TAG_NAME, "iframe")
                        except Exception:
                            iframes = []
                    if iframes:
                        break
                    time.sleep(0.5)

            if not iframes:
                if _read_token():
                    logger.info('✅ Turnstile подтверждён (токен найден)')
                    return True
                self.last_turnstile_error = "Cloudflare Turnstile завис на проверке (плохой прокси или бан)"
                logger.error(self.last_turnstile_error)
                return False

            clicked = False
            for iframe in iframes:
                try:
                    self.driver.switch_to.frame(iframe)
                    self._random_delay(0.5, 1.0)
                    checkbox = WebDriverWait(self.driver, 10).until(
                        EC.element_to_be_clickable(
                            (By.CSS_SELECTOR,
                             "[aria-label*='challenge'], "
                             "#challenge-stage .ctp-checkbox-label, "
                             "label[for='checkbox']")
                        )
                    )
                    self.driver.execute_script("arguments[0].click();", checkbox)
                    self.driver.switch_to.default_content()
                    logger.info('✅ Чекбокс Turnstile нажат в iframe')
                    clicked = True
                    break
                except Exception as fe:
                    logger.debug(f'Не удалось кликнуть Turnstile во вложенном iframe: {fe}')
                    self.driver.switch_to.default_content()

            if not clicked and turnstile_container:
                try:
                    self.driver.execute_script(
                        "arguments[0].scrollIntoView({block: 'center'});", turnstile_container
                    )
                    self._random_delay(0.5, 1.0)
                    inner = turnstile_container.find_elements(By.TAG_NAME, "iframe")
                    if inner:
                        self.driver.switch_to.frame(inner[0])
                        self._random_delay(0.3, 0.7)
                        checkbox = WebDriverWait(self.driver, 10).until(
                            EC.element_to_be_clickable(
                                (By.CSS_SELECTOR,
                                 "[aria-label*='challenge'], "
                                 "#challenge-stage .ctp-checkbox-label, "
                                 "label[for='checkbox']")
                            )
                        )
                        self.driver.execute_script("arguments[0].click();", checkbox)
                        self.driver.switch_to.default_content()
                        logger.info('✅ Turnstile нажат через вложенный iframe')
                        clicked = True
                    else:
                        self.driver.execute_script("arguments[0].click();", turnstile_container)
                        clicked = True
                except Exception as ce:
                    logger.debug(f'Не удалось кликнуть Turnstile через контейнер: {ce}')
                    self.driver.switch_to.default_content()

            logger.info('Ожидаем токен Turnstile…')
            for _ in range(15):
                if getattr(self, "_is_cancelled", None) and self._is_cancelled():
                    return False
                if _read_token():
                    logger.info('✅ Turnstile подтверждён (токен найден)')
                    self._random_delay(1.0, 2.0)
                    return True
                self._random_delay(1.0, 1.0)

            self.last_turnstile_error = "Cloudflare Turnstile завис на проверке (плохой прокси или бан)"
            logger.error(self.last_turnstile_error)
            return False
        except Exception as e:
            logger.warning(f'Ошибка обработки Turnstile: {e}')
            return False

    def _human_check_visible(self):
        """Определяет видимую проверку, не взаимодействуя с ней."""
        checks = (
            ".QapTcha .Slider, .Slider, .cf-turnstile, iframe[src*='challenges.cloudflare.com'], "
            "iframe[src*='turnstile'], iframe[src*='recaptcha']"
        )
        return any(element.is_displayed() for element in self.driver.find_elements(By.CSS_SELECTOR, checks)
                   if hasattr(element, "is_displayed"))

    def _vote_feedback(self):
        """Читает только видимые уведомления в текущем документе."""
        alerts = self.driver.find_elements(By.CSS_SELECTOR, ".alert, .notice, .flash, .vote-timer")
        return " ".join(" ".join(element.text.casefold().split()) for element in alerts
                        if hasattr(element, "is_displayed") and element.is_displayed()
                        and isinstance(element.text, str))

    def _login_page_error(self) -> str:
        from services.login_guard import login_page_error
        headings = (element.text for element in self.driver.find_elements(By.CSS_SELECTOR, 'h1, h2'))
        error = login_page_error(self.driver.title, headings)
        if not error:
            bodies = self.driver.find_elements(By.TAG_NAME, 'body')
            if bodies:
                error = login_page_error('', (), bodies[0].text[:160])
        return error

    def login(self, email: str, password: str, clear_cookies: bool = False) -> bool:
        """Log in to all.mmotop.ru"""
        from services.login_guard import LOGIN_FORM_TIMEOUT, LOGIN_PAGE_MISSING
        self.last_login_error = ""
        self._set_stage("login_page")
        try:
            logger.info(f'Вход в аккаунт: {email}')
            if not self._safe_get(self.login_url, max_retries=3, delay_base=2):
                if getattr(self, "last_navigation_error", "") == "ssl_certificate_error":
                    self.last_login_error = "Ошибка SSL-сертификата прокси (ERR_CERT_AUTHORITY_INVALID)"
                else:
                    self.last_login_error = "Не удалось загрузить страницу входа (отменено или ошибка сети)"
                logger.error(self.last_login_error)
                return False

            self.last_login_error = self._login_page_error()
            if self.last_login_error == LOGIN_PAGE_MISSING:
                logger.info('Страница входа не найдена. Повторно открываю её один раз в той же сессии')
                if self._safe_get(self.login_url, max_retries=1, delay_base=2):
                    self.last_login_error = self._login_page_error()
            if self.last_login_error:
                logger.error(self.last_login_error)
                return False

            # If requested, clear cookies and reload page to avoid session issues
            if clear_cookies:
                try:
                    self.driver.delete_all_cookies()
                    logger.info('Сохранённые данные входа очищены перед повтором')
                    if not self._safe_get(self.login_url, max_retries=2, delay_base=1):
                        if getattr(self, "last_navigation_error", "") == "ssl_certificate_error":
                            self.last_login_error = "Ошибка SSL-сертификата прокси (ERR_CERT_AUTHORITY_INVALID)"
                        else:
                            self.last_login_error = "Не удалось загрузить страницу входа после очистки cookies"
                        logger.error(self.last_login_error)
                        return False
                except Exception as ce:
                    logger.warning(f'Не удалось очистить данные входа: {ce}')
                self.last_login_error = self._login_page_error()
                if self.last_login_error:
                    logger.error(self.last_login_error)
                    return False

            # Check if already logged in (redirected away from sign_in)
            if "sign_in" not in self.driver.current_url:
                logger.info(f'Сессия уже открыта для {email} (переход на {self.driver.current_url})')
                return True

            # Wait for email field
            self._set_stage("login_form")
            try:
                email_field = WebDriverWait(self.driver, 15).until(
                    EC.presence_of_element_located((By.ID, "user_email"))
                )
            except TimeoutException:
                self.last_login_error = self._login_page_error()
                if self.last_login_error:
                    logger.error(self.last_login_error)
                    return False
                # Re-check if redirected in case of slower load/redirect
                if "sign_in" not in self.driver.current_url:
                    logger.info(f'Сессия уже открыта для {email} (после ожидания, переход на {self.driver.current_url})')
                    return True
                self.last_login_error = LOGIN_FORM_TIMEOUT
                logger.error(self.last_login_error)
                return False

            email_field.clear()
            self._random_delay(0.5, 1)
            email_field.send_keys(email)

            # Password field
            try:
                pass_field = self.driver.find_element(By.ID, "user_password")
            except NoSuchElementException:
                self.last_login_error = "Поле пароля не найдено"
                logger.error(self.last_login_error)
                return False

            pass_field.clear()
            self._random_delay(0.5, 1)
            pass_field.send_keys(password)

            if getattr(self, '_is_cancelled', None) and self._is_cancelled():
                self.last_login_error = 'Вход остановлен до отправки формы'
                return False

            from services.login_guard import LOGIN_ACCESS_RESTRICTED
            if self._human_check_visible():
                try:
                    self._solve_turnstile()
                except Exception as te:
                    logger.warning(f'Ошибка решения Turnstile при входе (не критично): {te}')
            if self._human_check_unresolved():
                self.last_login_error = LOGIN_ACCESS_RESTRICTED
                return False

            # Click login button (sign_in)
            self._random_delay(0.5, 1.5)
            try:
                login_btn = self.driver.find_element(By.CSS_SELECTOR, "input[name='sign_in']")
                if getattr(self, '_is_cancelled', None) and self._is_cancelled():
                    self.last_login_error = 'Вход остановлен до отправки формы'
                    return False
                login_btn.click()
            except NoSuchElementException:
                self.last_login_error = "Кнопка входа не найдена"
                logger.error(self.last_login_error)
                return False

            self._random_delay(3, 5)

            # Check if login succeeded (we should be on a different page)
            if "sign_in" in self.driver.current_url:
                error_msg = "Вход не удался (остались на странице авторизации)"
                try:
                    # Look for alert elements (e.g. incorrect credentials message)
                    error_elements = self.driver.find_elements(By.CSS_SELECTOR, ".alert, .alert-danger, .flash, .error, .error-messages, .alert-error")
                    for el in error_elements:
                        if el.is_displayed() and el.text.strip():
                            error_msg = f"Ошибка сайта: {el.text.strip()}"
                            break
                except Exception as ee:
                    logger.debug(f'Не удалось прочитать причину ошибки входа: {ee}')
                
                self.last_login_error = error_msg
                logger.error(self.last_login_error)
                return False

            if self._check_mmotop_ban():
                self.last_login_error = "account_banned"
                logger.warning(f'⚠️ Аккаунт заблокирован MMOTOP: {email}')
                return False

            logger.info(f'✅ Вход выполнен: {email}')
            self._set_stage("authenticated")
            self._random_delay(1, 2)
            return True

        except Exception as e:
            error_class = e.__class__.__name__
            self.last_login_error = f"Ошибка входа ({error_class}): {str(e)[:120]}"
            logger.error(f'Ошибка входа для {email}: {e}')
            return False

    def vote(self, nickname: str, take_screenshot: bool = False, is_final_attempt: bool = False) -> dict:
        """
        Perform the voting process for a logged-in account.
        Returns: {"success": bool, "screenshot": path, "error": str}
        """
        result = {
            "success": False,
            "screenshot": "",
            "error": "",
            "stage": self.last_stage,
            "exit_ip": "",
        }

        try:
            # Navigate to vote page
            self._set_stage("vote_page")
            logger.info(f'Переход на страницу голосования: {self.server_url}')
            if not self._safe_get(self.server_url, max_retries=3, delay_base=3):
                if getattr(self, "last_navigation_error", "") == "ssl_certificate_error":
                    result["error"] = "Ошибка SSL-сертификата прокси (ERR_CERT_AUTHORITY_INVALID)"
                else:
                    result["error"] = "Не удалось загрузить страницу голосования (отменено или ошибка сети)"
                logger.error(result["error"])
                return result

            # Check if account is banned
            if self._check_mmotop_ban():
                logger.warning(f'⚠️ Аккаунт заблокирован: {self.driver.current_url}')
                result["error"] = "account_banned"
                return result

            # Check if redirected to profile (means account is not activated)
            if "/profile" in self.driver.current_url:
                logger.warning(f'⚠️ Аккаунт не подтверждён (переход в профиль): {self.driver.current_url}')
                result["error"] = "account_not_activated"
                return result

            feedback = self._vote_feedback()
            if ("вы сможете проголосовать через" in feedback or
                    ("вы уже голосовали сегодня" in feedback and "если вы уже голосовали сегодня" not in feedback)):
                result.update(success=True, already_voted=True)
                next_allowed = parse_next_vote_allowed(feedback)
                if next_allowed:
                    result["next_vote_allowed"] = next_allowed
                if take_screenshot:
                    result["screenshot"] = self._capture_failure_screenshot()
                return result

            if self._human_check_visible():
                try:
                    self._solve_qaptcha()
                except Exception as qe:
                    logger.warning(f'Ошибка решения QapTcha (не критично): {qe}')
                turnstile_ok = True
                try:
                    turnstile_ok = self._solve_turnstile()
                except Exception as te:
                    logger.warning(f'Ошибка решения Turnstile (не критично): {te}')
                if turnstile_ok is False:
                    result["error"] = self.last_turnstile_error or "Cloudflare Turnstile завис на проверке (плохой прокси или бан)"
                    return result
            if self._human_check_unresolved():
                result["error"] = VOTE_MANUAL_CHECK_REQUIRED
                return result
            if self._login_page_error():
                result["error"] = VOTE_FORM_BLOCKED
                return result

            # Ищем видимые штатные элементы бесплатной формы (до 10с после анимации QapTcha).
            fields = "#check_vote_form #charname input, #check_vote_form input#charname, #check_vote_form input[name*='charname'], input#charname"
            buttons = "#check_vote_form input[type='submit'], #check_vote_form button[type='submit']"
            def enabled_element(driver, selector):
                return next((element for element in driver.find_elements(By.CSS_SELECTOR, selector)
                             if element.is_displayed() and element.is_enabled()), False)

            try:
                field = WebDriverWait(self.driver, 10).until(lambda driver: enabled_element(driver, fields))
                field.clear()
                field.send_keys(nickname)
                button = WebDriverWait(self.driver, 10).until(lambda driver: enabled_element(driver, buttons))
            except TimeoutException:
                result["error"] = VOTE_MANUAL_CHECK_REQUIRED if self._human_check_unresolved() else VOTE_FORM_BLOCKED
                return result
            if self._human_check_visible():
                turnstile_ok = True
                try:
                    turnstile_ok = self._solve_turnstile()
                except Exception as te:
                    logger.warning(f'Ошибка решения Turnstile перед отправкой: {te}')
                if turnstile_ok is False:
                    result["error"] = self.last_turnstile_error or "Cloudflare Turnstile завис на проверке (плохой прокси или бан)"
                    return result
            if self._human_check_unresolved():
                result["error"] = VOTE_MANUAL_CHECK_REQUIRED
                return result
            if not button.is_displayed() or not button.is_enabled():
                result["error"] = VOTE_FORM_BLOCKED
                return result

            self._set_stage("submit")
            self._begin_submission()
            button.click()

            self._set_stage("confirm")
            post_feedback = [""]
            def current_response(_):
                if getattr(self, '_is_cancelled', None) and self._is_cancelled():
                    return 'stopped'
                feedback = self._vote_feedback()
                if any(marker in feedback for marker in (
                    "голос принят", "голос успешно отправлен", "ваш голос засчитан",
                    "вы сможете проголосовать через", "вы уже голосовали сегодня",
                )) and "если вы уже голосовали сегодня" not in feedback:
                    post_feedback[0] = feedback
                    return 'accepted'
                if self._human_check_unresolved():
                    return 'blocked'
                return False

            try:
                response = WebDriverWait(self.driver, min(30, max(5, int(config.SELENIUM_TIMEOUT)))).until(current_response)
            except TimeoutException:
                response = 'unknown'
            if response != 'accepted':
                message = {
                    'blocked': VOTE_MANUAL_CHECK_REQUIRED,
                    'stopped': 'Проверка ответа остановлена; ожидается сверка истории',
                    'unknown': VOTE_RESPONSE_UNKNOWN,
                }[response]
                result.update(uncertain=True, error=message)
                return result

            next_allowed = parse_next_vote_allowed(post_feedback[0])
            if next_allowed:
                result["next_vote_allowed"] = next_allowed

            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            nick_clean = nickname.replace(" ", "_")[:20]
            try:
                if take_screenshot:
                    filename = f"success_{nick_clean}_{ts}.png"
                    filepath = os.path.join(SCREENSHOTS_DIR, filename)
                    os.makedirs(SCREENSHOTS_DIR, exist_ok=True)
                    self.driver.save_screenshot(filepath)
                    logger.info(f'✅ Скриншот результата сохранён: {filepath}')
                    result["screenshot"] = filepath
            except Exception as sse:
                logger.warning(f'Не удалось сохранить скриншот результата: {sse}')

            result["success"] = True
            self._set_stage("submitted")
            return result

        except Exception as e:
            result["error"] = f"Vote process error: {str(e)[:200]}"
            result['uncertain'] = self._submit_started
            logger.error(result["error"])
            return result

    def logout(self):
        """Log out from the site"""
        try:
            if self._safe_get(f"{config.MMOTOP_URL}/users/sign_out", max_retries=2, delay_base=2):
                logger.info('✅ Выход выполнен')
            else:
                logger.warning('Страница выхода недоступна; сессия могла уже завершиться')
        except Exception as e:
            logger.warning(f'Ошибка выхода, можно продолжить: {e}')

    def _capture_failure_screenshot(self, email: str = "") -> str:
        """Сохранить обезличенный диагностический снимок перед закрытием браузера."""
        if not self.driver:
            return ""
        try:
            os.makedirs(SCREENSHOTS_DIR, exist_ok=True)
            account_tag = hashlib.sha256((email or "unknown").encode("utf-8")).hexdigest()[:10]
            stage = re.sub(r"[^a-z0-9_-]+", "_", (self.last_stage or "unknown").lower())[:30]
            ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
            filepath = os.path.join(SCREENSHOTS_DIR, f"error_{stage}_{account_tag}_{ts}.png")
            self.driver.save_screenshot(filepath)
            logger.info(f'Диагностический скриншот сохранён: {filepath}')
            return filepath
        except Exception as e:
            logger.warning(f'Не удалось сохранить диагностический скриншот: {e}')
            return ""

    def close(self):
        """Штатно закрыть драйвер, затем точечно убрать оставшиеся процессы."""
        driver = self.driver
        service_process = getattr(self._service, "process", None)
        if driver:
            # Обновляем снимок PID перед закрытием: Chrome мог создать новые
            # дочерние процессы после первоначального запуска.
            self._register_owned_processes()

        service_alive = True
        if service_process is not None:
            try:
                service_alive = service_process.poll() is None
            except Exception:
                service_alive = False

        if driver and service_alive:
            finished = threading.Event()
            quit_error = []

            def quit_driver():
                try:
                    driver.quit()
                except Exception as error:
                    quit_error.append(error)
                finally:
                    finished.set()

            quit_thread = threading.Thread(
                target=quit_driver,
                name="mmovote-driver-quit",
                daemon=True,
            )
            quit_thread.start()
            if not finished.wait(timeout=5):
                logger.warning('ChromeDriver не ответил на quit за 5 секунд; выполняю точечную очистку')
            elif quit_error:
                logger.debug(f'ChromeDriver quit завершился с ошибкой: {quit_error[0]}')
        elif driver:
            logger.debug('ChromeDriver уже завершён; запрос quit к мёртвому localhost пропущен')

        # Только после штатного quit завершаем то, что действительно осталось.
        self._terminate_owned_processes()
        self._unregister_owned_processes()
        self.driver = None
        self._service = None
        self._cleanup_extension_dir()
        self._release_browser_slot()

    def _begin_submission(self):
        """Сохранить намерение и закрепить IP перед единственным кликом."""
        if getattr(self, '_is_cancelled', None) and self._is_cancelled():
            raise RuntimeError('Отправка остановлена до обращения к форме')
        if self.before_submit:
            self.before_submit()
        if getattr(self, '_voting_proxy', '') and self.exit_ip:
            from db.models import claim_proxy_exit_ip
            if not claim_proxy_exit_ip(self._voting_proxy, self.exit_ip):
                raise RuntimeError('Отправка остановлена: внешний IP уже занят другим голосом')
        if getattr(self, '_is_cancelled', None) and self._is_cancelled():
            raise RuntimeError('Отправка остановлена до обращения к форме')
        self._submit_started = True

    def run_account(self, email: str, password: str, nickname: str,
                    proxy: str = "", take_screenshot: bool = False,
                    force_proxy_check: bool = True,
                    is_cancelled = None,
                    server_id: str = "") -> dict:
        """
        Complete voting cycle for one account.
        - Checks proxy first (if provided or assigned)
        - Tries up to 3 different proxies if the first fails
        - Logs in, votes, logs out
        """
        self._submit_started = False
        self._voting_proxy = ''
        max_attempts = 3 if config.USE_PROXY else 1
        if server_id:
            self.set_server_id(server_id)
        current_proxy = proxy
        tried_proxies = set()
        
        result = {"success": False, "screenshot": "", "error": ""}

        # Stash cancel-checker on the instance so internal helpers (_safe_get,
        # Вложенные операции проверяют отмену между действиями браузера.
        self._is_cancelled = is_cancelled

        from utils.proxy import resolve_and_verify_proxy
        from db.models import update_proxy_status, get_proxy_exit_ip

        resolved_proxy = ""

        try:
            for attempt in range(max_attempts):
                if is_cancelled and is_cancelled():
                    logger.info('Голосование отменено; повторы остановлены')
                    result["error"] = "Отменено пользователем"
                    return result

                resolved_proxy = ""
                self.exit_ip = ""
                if config.USE_PROXY:
                    self._set_stage("proxy_check")
                    # Determine proxy to check
                    if current_proxy and current_proxy not in tried_proxies:
                        resolved_proxy = resolve_and_verify_proxy(
                            current_proxy, force_proxy_check, claim_for_vote=True
                        )
                        if not resolved_proxy:
                            tried_proxies.add(current_proxy)
                            # Fallback to any working proxy if assigned fails
                            resolved_proxy = resolve_and_verify_proxy(
                                "", force_check=True, claim_for_vote=True
                            )
                    else:
                        resolved_proxy = resolve_and_verify_proxy(
                            "", force_check=True, claim_for_vote=True
                        )

                    # Ensure we don't try same proxy again
                    if resolved_proxy and resolved_proxy in tried_proxies:
                        for _ in range(5):
                            resolved_proxy = resolve_and_verify_proxy(
                                "", force_check=True, claim_for_vote=True
                            )
                            if not resolved_proxy or resolved_proxy not in tried_proxies:
                                break

                    if resolved_proxy:
                        tried_proxies.add(resolved_proxy)
                        self.exit_ip = get_proxy_exit_ip(resolved_proxy)
                        self._voting_proxy = resolved_proxy
                    else:
                        # No more working proxies available in database
                        if attempt == 0:
                            result["error"] = "нет доступных рабочих прокси"
                            result['deferred'] = True
                            result['stage'] = 'proxy_check'
                            logger.warning('Голосование отложено: %s', result["error"])
                            return result
                        else:
                            break
                else:
                    resolved_proxy = ""

                from utils.proxy import redact_proxy
                logger.info(
                    f"Прокси для попытки {attempt + 1}/{max_attempts}: {(redact_proxy(resolved_proxy) if resolved_proxy else 'без прокси')}"
                )

                try:
                    if is_cancelled and is_cancelled():
                        logger.info('Голосование отменено до запуска браузера')
                        result["error"] = "Отменено пользователем"
                        return result

                    logger.info(f'=== Запуск попытки голосования {attempt + 1} для {email} ===')

                    # Создать браузер с постоянным профилем. Если профиль остался
                    # заблокирован после аварийного завершения Chromium, один раз
                    # запустить чистую временную сессию с тем же уже проверенным IP.
                    try:
                        self._create_driver(proxy=resolved_proxy or "", email=email)
                    except Exception as driver_error:
                        if (
                            config.USE_PERSISTENT_PROFILES
                            and email
                            and self._is_persistent_profile_error(driver_error)
                        ):
                            logger.warning(
                                'Постоянный профиль Chromium недоступен; выполняю один безопасный запуск без него'
                            )
                            self.close()
                            self._create_driver(
                                proxy=resolved_proxy or "",
                                email="",
                                use_persistent_profile=False,
                            )
                        else:
                            raise

                    # Login (clear cookies if this is a retry attempt)
                    if not self.login(email, password, clear_cookies=(attempt > 0)):
                        from services.login_guard import LOGIN_SITE_ERRORS, LOGIN_FORM_TIMEOUT
                        login_err = self.last_login_error or "Login failed"
                        failure_screenshot = self._capture_failure_screenshot(email)
                        if failure_screenshot:
                            result["screenshot"] = failure_screenshot
                        self.close()

                        if login_err in (*LOGIN_SITE_ERRORS, LOGIN_FORM_TIMEOUT):
                            result.update(error=login_err, stage=self.last_stage)
                            logger.warning('Форма входа недоступна. Повторы текущей операции остановлены')
                            return result

                        # Check for explicit wrong credentials or ban messages
                        is_cred_error = bool(account_error_status(login_err))

                        if is_cred_error:
                            result["error"] = login_err
                            logger.error(f'Ошибка аккаунта или пароля; повторы остановлены: {login_err}')
                            return result

                        # Otherwise mark proxy as failed in database only for proxy/network-like failures.
                        if resolved_proxy and self._should_mark_proxy_failed(login_err):
                            try:
                                from db.models import get_db, update_proxy_status
                                conn = get_db()
                                row = conn.execute("SELECT id FROM proxies WHERE proxy=?", (resolved_proxy,)).fetchone()
                                if row:
                                    update_proxy_status(row["id"], "failed")
                                    logger.info(f'Нерабочий прокси помечен как завершилась ошибкой: {redact_proxy(resolved_proxy)}')
                            except Exception as db_err:
                                logger.warning(f'Не удалось отметить прокси нерабочим: {db_err}')

                        logger.warning(f'Попытка {attempt + 1} завершилась ошибкой: {login_err}. Повторяем…')
                        result["error"] = login_err
                        result["stage"] = self.last_stage
                        result["exit_ip"] = self.exit_ip
                        
                        if resolved_proxy:
                            try:
                                from db.models import release_proxy
                                release_proxy(resolved_proxy)
                            except:
                                pass
                        resolved_proxy = ""
                        continue

                    # Vote (no screenshot by default)
                    if is_cancelled and is_cancelled():
                        logger.info('Голосование отменено до отправки')
                        self.close()
                        result["error"] = "Отменено пользователем"
                        return result

                    vote_res = self.vote(nickname, take_screenshot=take_screenshot, is_final_attempt=(attempt == max_attempts - 1))
                    if not vote_res["success"]:
                        vote_err = vote_res.get("error", "Vote failed")
                        if not vote_res.get("screenshot"):
                            vote_res["screenshot"] = self._capture_failure_screenshot(email)
                        self.close()

                        vote_res["proxy"] = resolved_proxy
                        vote_res["exit_ip"] = self.exit_ip
                        vote_res["stage"] = self.last_stage

                        # После клика результат может быть неопределённым. Повторная
                        # отправка тем же аккаунтом создаёт дубликат, поэтому сначала
                        # нужна фоновая проверка истории MMOTOP.
                        if vote_err in VOTE_FORM_STOPS:
                            logger.warning('Новые отправки остановлены: %s', vote_err)
                            return vote_res
                        if vote_res.get("uncertain"):
                            logger.warning('Результат отправки неопределён; повторная отправка отключена')
                            return vote_res

                        # Mark proxy as failed only for proxy/network-like failures.
                        if resolved_proxy and self._should_mark_proxy_failed(vote_err):
                            try:
                                from db.models import get_db, update_proxy_status
                                conn = get_db()
                                row = conn.execute("SELECT id FROM proxies WHERE proxy=?", (resolved_proxy,)).fetchone()
                                if row:
                                    update_proxy_status(row["id"], "failed")
                                    logger.info(f'Прокси помечен как failed после сетевой ошибки: {redact_proxy(resolved_proxy)}')
                            except Exception as db_err:
                                logger.warning(f'Не удалось отметить прокси нерабочим: {db_err}')

                        if account_error_status(vote_err):
                            result["error"] = vote_err
                            logger.error('Аккаунт MMOTOP недоступен; повторы остановлены: %s', vote_err)
                            return result

                        logger.warning(f'Попытка {attempt + 1} голосования завершилась ошибкой: {vote_err}. Повторяем…')
                        result["error"] = vote_err
                        
                        if resolved_proxy:
                            try:
                                from db.models import release_proxy
                                release_proxy(resolved_proxy)
                            except:
                                pass
                        resolved_proxy = ""
                        continue

                    # Success!
                    result = vote_res
                    result["proxy"] = resolved_proxy
                    result["exit_ip"] = self.exit_ip
                    result["stage"] = self.last_stage
                    self.close()
                    logger.info(f'=== Завершено {email}: отправка успешна ===')
                    return result

                except Exception as e:
                    run_err = f"Run error: {str(e)[:200]}"
                    logger.error(run_err)
                    failure_screenshot = self._capture_failure_screenshot(email)
                    self.close()

                    # Ошибки самого Chromium/кода не должны портить рейтинг прокси.
                    if resolved_proxy and self._should_mark_proxy_failed(run_err):
                        try:
                            from db.models import get_db, update_proxy_status
                            conn = get_db()
                            row = conn.execute("SELECT id FROM proxies WHERE proxy=?", (resolved_proxy,)).fetchone()
                            if row:
                                update_proxy_status(row["id"], "failed")
                                logger.info(f'Прокси помечен как failed после исключения сети: {redact_proxy(resolved_proxy)}')
                        except Exception as db_err:
                            logger.warning(f'Не удалось отметить прокси нерабочим: {db_err}')

                    result["error"] = run_err
                    result['uncertain'] = self._submit_started
                    result["stage"] = self.last_stage
                    result["exit_ip"] = self.exit_ip
                    if failure_screenshot:
                        result["screenshot"] = failure_screenshot
                    if resolved_proxy:
                        try:
                            from db.models import release_proxy
                            release_proxy(resolved_proxy)
                        except:
                            pass
                    resolved_proxy = ""
                    if result['uncertain']:
                        return result
                    if attempt == max_attempts - 1:
                        return result

                    logger.warning(f'Попытка {attempt + 1} прервана исключением; повторяем…')
                    continue
        finally:
            if resolved_proxy:
                try:
                    from db.models import release_proxy
                    release_proxy(resolved_proxy)
                except:
                    pass

        return result

    def run_all_active(self, is_cancelled = None) -> list[dict]:
        """
        Run voting for all active accounts sequentially.
        Each account gets its own proxy (auto-assigned) and browser session.
        """
        from db.models import get_active_accounts
        from services.voting import run_vote

        accounts = get_active_accounts()
        if not accounts:
            logger.info('Нет аккаунтов, готовых к голосованию')
            return []

        results = []
        for account in accounts:
            if is_cancelled and is_cancelled():
                logger.info('Голосование отменено пользователем или администратором')
                break

            # Add delay between accounts (human-like)
            delay = random.randint(config.VOTE_DELAY_MIN, config.VOTE_DELAY_MAX)
            logger.info(f'Ожидание {delay} секунд перед следующим аккаунтом…')
            
            # Sleep in small chunks to support responsive cancellation
            sleep_elapsed = 0
            while sleep_elapsed < delay:
                if is_cancelled and is_cancelled():
                    break
                time.sleep(1)
                sleep_elapsed += 1
                
            if is_cancelled and is_cancelled():
                logger.info('Голосование отменено пользователем или администратором')
                break

            # Изолированный запуск: ошибка/лимит одного аккаунта не останавливает очередь.
            try:
                result = run_vote(account, is_cancelled)
            except Exception as exc:
                logger.exception('Ошибка запуска голосования для %s: %s', account.get("email", account["id"]), exc)
                results.append({
                    "email": account["email"],
                    "nickname": account.get("nickname", ""),
                    "success": False,
                    "error": f"Техническая ошибка: {str(exc)[:150]}",
                })
                continue

            if not result.get("success") or result.get("skipped"):
                logger.warning(
                    'Аккаунт %s завершён без отправки или пропущен (%s); продолжаем очередь',
                    account.get("email", account["id"]),
                    result.get("error", "неизвестно"),
                )
                results.append({
                    "email": account["email"],
                    "nickname": account.get("nickname", ""),
                    "success": bool(result.get("success")),
                    "error": result.get("error", ""),
                })
                continue

            results.append({
                "email": account["email"],
                "nickname": account.get("nickname", ""),
                "success": result["success"],
                "error": result.get("error", ""),
            })

            # Save progress
            add_log(0, "vote_cycle_complete",
                    f"Voted {sum(1 for r in results if r['success'])}/"
                    f"{len(results)} accounts")

        return results