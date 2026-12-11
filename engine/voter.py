"""
Vote Engine — Core automation for all.mmotop.ru (Playwright + Patchright)
"""
import os
import time
import random
import json
import tempfile
import logging
import re
import threading
from datetime import datetime
from typing import Optional, Callable

import config
from db.models import add_log, get_proxy_exit_ip, update_proxy_status, get_db, add_proxy, release_proxy
from engine.browser_factory import create_browser, close_browser
from engine import vote_process
from services.login_guard import (
    VOTE_FORM_BLOCKED, VOTE_FORM_STOPS, VOTE_MANUAL_CHECK_REQUIRED,
    VOTE_RESPONSE_UNKNOWN, LOGIN_PAGE_MISSING, LOGIN_ACCESS_RESTRICTED,
    LOGIN_FORM_TIMEOUT, login_page_error,
)
from utils.account_errors import account_error_status
from utils.proxy import parse_proxy, redact_proxy, resolve_and_verify_proxy, check_proxy
from utils.proxy_budget import ProxyBudget, ProxyBudgetExceeded, current_budget, proxy_budget_scope
from utils.logging_setup import set_current_email

logger = logging.getLogger("mmovote.engine")
SCREENSHOTS_DIR = "screenshots"


class VoteEngine:
    _browser_slots = threading.BoundedSemaphore(config.MAX_CONCURRENT_VOTES)
    _registry_lock = threading.RLock()

    def __init__(self, server_id: str = ""):
        self.playwright = None
        self.context = None
        self.page = None
        self.server_id = str(server_id or config.SERVER_ID)
        self.server_url = f"{config.MMOTOP_URL}/servers/{self.server_id}/votes/new"
        self.login_url = f"{config.MMOTOP_URL}/users/sign_in"
        self.last_login_error = ""
        self.last_stage = "created"
        self.exit_ip = ""
        self._browser_slot_path = ""
        self._browser_semaphore_acquired = False
        self.before_submit = None
        self._submit_started = False
        self.last_turnstile_error = ""
        self._voting_proxy = ""
        self._is_cancelled = None
        self.current_email = None

    def _set_stage(self, stage: str):
        self.last_stage = stage
        logger.info(f'Этап голосования: {stage}')

    def set_server_id(self, server_id: str = ""):
        self.server_id = str(server_id or config.SERVER_ID)
        self.server_url = f"{config.MMOTOP_URL}/servers/{self.server_id}/votes/new"

    def _check_mmotop_ban(self) -> bool:
        try:
            source = (self.page.content() or "").lower()
            if "ваш аккаунт забанен" in source or ("создать тикет" in source and "забанен" in source):
                return True
        except Exception:
            pass
        return False

    @staticmethod
    def _is_captcha_only_error(error: str) -> bool:
        low = (error or "").strip().lower()
        if not low:
            return False
        captcha_markers = (
            "turnstile_missing",
            "turnstile_failed_passive",
            "turnstile_failed_timeout",
            "turnstile_appeared_late",
            "turnstile_bad_return",
            "failed_captcha",
        )
        return any(marker in low for marker in captcha_markers)

    def _should_mark_proxy_failed(self, error: str) -> bool:
        if account_error_status(error) or self._is_captcha_only_error(error):
            return False
        lower = (error or "").lower()
        network_markers = (
            "proxy", "прокси", "ошибка сети", "connection reset", "connection refused",
            "connection aborted", "timed out", "timeout", "таймаут", "err_proxy", "err_tunnel",
            "err_connection", "err_ssl", "err_cert", "ssl-сертифик", "502 bad gateway",
            "503 service", "504 gateway",
        )
        browser_only_markers = (
            "host='localhost'", 'host="localhost"', '127.0.0.1', "session not created",
            "session deleted", "chrome not reachable", "renderer", "chrome failed to start",
            "tab crashed", "no such window", "invalid session", "user data directory is already in use",
        )
        if any(marker in lower for marker in browser_only_markers):
            return False
        return any(marker in lower for marker in network_markers)

    def _mark_current_proxy_failed(self, reason: str = "") -> bool:
        """Помечает текущий прокси failed и сбрасывает привязку у аккаунта в одной транзакции (не для ошибок капчи)."""
        if reason and self._is_captcha_only_error(reason):
            logger.info(
                f"Ошибка капчи ({reason}) — прокси {redact_proxy(self._voting_proxy)} остаётся working"
            )
            return False
        if not self._voting_proxy or not self.current_email:
            logger.warning(
                f"Пропуск _mark_current_proxy_failed: proxy={bool(self._voting_proxy)}, email={bool(self.current_email)}"
            )
            return False
        try:
            conn = get_db()
            with conn:
                conn.execute("UPDATE proxies SET status='failed' WHERE proxy=?", (self._voting_proxy,))
                conn.execute("UPDATE accounts SET proxy=NULL WHERE email=?", (self.current_email,))
            return True
        except Exception as e:
            logger.error(f"Ошибка БД в _mark_current_proxy_failed для {self.current_email}: {e}")
            return False

    def _parse_proxy_for_browser(self, proxy: str) -> dict:
        parsed = parse_proxy(proxy)
        if not parsed:
            raise ValueError("Invalid proxy format")
        return {
            "scheme": parsed["type"], "host": parsed["host"], "port": int(parsed["port"]),
            "username": parsed.get("user", ""), "password": parsed.get("pass_", ""),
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
            try: os.unlink(path)
            except (FileNotFoundError, OSError): pass
            return
        temp_path = f"{path}.{os.getpid()}.tmp"
        try:
            with open(temp_path, "w", encoding="utf-8") as file:
                json.dump(data, file, ensure_ascii=False)
            os.replace(temp_path, path)
        except OSError as error:
            try: os.unlink(temp_path)
            except OSError: pass

    @staticmethod
    def _same_process(process, created_at) -> bool:
        try: return abs(float(process.create_time()) - float(created_at)) < 1.0
        except (TypeError, ValueError, OSError): return False

    def _register_owned_processes(self) -> None:
        try:
            import psutil
            owner = psutil.Process(os.getpid())
            children = []
            for child in owner.children(recursive=True):
                try:
                    if "chrom" in (child.name() or "").lower():
                        children.append({"pid": child.pid, "created_at": child.create_time()})
                except (psutil.Error, OSError):
                    continue
            with self._registry_lock:
                registry = self._read_process_registry()
                if children:
                    registry[str(os.getpid())] = {
                        "owner_pid": os.getpid(),
                        "owner_created_at": owner.create_time(),
                        "processes": children,
                    }
                else:
                    registry.pop(str(os.getpid()), None)
                self._write_process_registry(registry)
        except Exception:
            pass

    def _unregister_owned_processes(self) -> None:
        self._register_owned_processes()

    @classmethod
    def cleanup_registered_orphans(cls, include_current_owner: bool = False) -> int:
        try:
            import psutil
        except ImportError:
            return 0
        cleaned = 0
        retained = {}
        with cls._registry_lock:
            registry = cls._read_process_registry()
            for pid, entry in registry.items():
                owner_alive = False
                owner_pid = int(entry.get("owner_pid", 0) or 0)
                try:
                    owner = psutil.Process(owner_pid)
                    owner_alive = cls._same_process(owner, entry.get("owner_created_at"))
                except Exception:
                    owner_alive = False
                if owner_alive and not (include_current_owner and owner_pid == os.getpid()):
                    retained[pid] = entry
                    continue
                for proc_info in entry.get("processes", []):
                    try:
                        proc = psutil.Process(int(proc_info.get("pid", 0)))
                        if (
                            cls._same_process(proc, proc_info.get("created_at"))
                            and "chrom" in (proc.name() or "").lower()
                        ):
                            proc.kill()
                            cleaned += 1
                    except Exception:
                        continue
            cls._write_process_registry(retained)
        return cleaned

    def _acquire_browser_slot(self) -> None:
        if self._browser_semaphore_acquired:
            return
        timeout = max(5, min(int(config.SELENIUM_TIMEOUT), 120))
        if not self._browser_slots.acquire(timeout=timeout):
            raise RuntimeError("лимит Chromium занят")
        self._browser_semaphore_acquired = True
        deadline = time.monotonic() + timeout
        slot_count = max(1, int(config.MAX_CONCURRENT_VOTES))
        while time.monotonic() < deadline:
            for index in range(slot_count):
                path = os.path.join(tempfile.gettempdir(), f"mmovote_browser_{index}.lock")
                try:
                    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                    try: os.write(fd, str(os.getpid()).encode("ascii"))
                    finally: os.close(fd)
                    self._browser_slot_path = path
                    return
                except FileExistsError:
                    stale = False
                    try:
                        import psutil
                        with open(path, "r", encoding="ascii") as file: owner_text = file.read().strip()
                        stale = not (owner_text.isdigit() and psutil.pid_exists(int(owner_text)))
                    except Exception:
                        stale = True
                    if stale:
                        try: os.unlink(path)
                        except OSError: pass
            time.sleep(0.2)
        self._release_browser_slot()
        raise RuntimeError("лимит Chromium занят")

    def _release_browser_slot(self) -> None:
        path = self._browser_slot_path
        self._browser_slot_path = ""
        if path:
            try:
                with open(path, "r", encoding="ascii") as file: owner_text = file.read().strip()
                if owner_text == str(os.getpid()): os.unlink(path)
            except (FileNotFoundError, OSError):
                pass
        if self._browser_semaphore_acquired:
            self._browser_semaphore_acquired = False
            self._browser_slots.release()

    def _cleanup_extension_dir(self) -> None:
        pass

    def _create_browser(self, proxy: str = "", email: str = "", use_persistent_profile: Optional[bool] = None):
        self._set_stage("driver_start")
        if use_persistent_profile is None:
            use_persistent_profile = config.USE_PERSISTENT_PROFILES

        proxy_dict = None
        if proxy:
            try:
                proxy_dict = self._parse_proxy_for_browser(proxy)
            except Exception as e:
                logger.warning(f"Невозможно распарсить прокси '{proxy}': {e}")
                proxy_dict = None

        user_data_dir = None
        if use_persistent_profile and email:
            safe = email.replace("@", "_at_").replace(".", "_")
            user_data_dir = os.path.join(config.PROFILES_DIR, safe)
            os.makedirs(user_data_dir, exist_ok=True)

        self._acquire_browser_slot()
        try:
            self.playwright, self.context, self.page = create_browser(
                proxy=proxy_dict,
                headless=config.HEADLESS,
                chromium_path=config.CHROMIUM_PATH,
                user_data_dir=user_data_dir,
            )
            self._register_owned_processes()
        except Exception:
            self._release_browser_slot()
            raise

        self._set_stage("browser_ready")

    def _random_delay(self, min_s: float = 1.0, max_s: float = 3.0):
        time.sleep(random.uniform(min_s, max_s))

    def _safe_get(self, url: str, max_retries: int = 3, delay_base: int = 2) -> bool:
        self.last_navigation_error = ""
        for attempt in range(max_retries):
            if self._is_cancelled and self._is_cancelled():
                return False
            try:
                self.page.goto(url, wait_until="domcontentloaded", timeout=45000)
                self.page.wait_for_timeout(delay_base * 1000)
                title = (self.page.title() or "").lower()
                source = (self.page.content() or "").lower()
                if "502 bad gateway" not in title and "503 service" not in title and "504 gateway" not in title:
                    return True
            except Exception as e:
                err_text = str(e).lower()
                if "timeout" in err_text:
                    # На таймаут делаем один reload и повторяем попытку в рамках той же итерации
                    try:
                        self.page.reload(wait_until="domcontentloaded", timeout=45000)
                        self.page.wait_for_timeout(delay_base * 1000)
                        title = (self.page.title() or "").lower()
                        source = (self.page.content() or "").lower()
                        if "502 bad gateway" not in title and "503 service" not in title and "504 gateway" not in title:
                            return True
                    except Exception:
                        pass
                if any(marker in err_text for marker in ("err_cert", "ssl_", "ssl-certificate", "ssl_certificate", "cert_authority_invalid", "net::err_cert")):
                    self.last_navigation_error = "ssl_certificate_error"
                    return False
            time.sleep(delay_base * (2 ** attempt) + random.uniform(0.5, 1.5))
        return False

    def _login_page_error(self) -> str:
        try:
            headings = []
            for tag in ("h1", "h2"):
                locs = self.page.locator(tag).all()
                for el in locs:
                    try:
                        headings.append(el.inner_text() or "")
                    except Exception:
                        pass
        except Exception:
            headings = []
        return login_page_error(self.page.title() or "", headings)

    def login(self, email: str, password: str, clear_cookies: bool = False) -> bool:
        from services.login_guard import LOGIN_FORM_TIMEOUT
        self.last_login_error = ""
        self._set_stage("login_page")

        try:
            if not self._safe_get(self.login_url, max_retries=3, delay_base=2):
                self.last_login_error = "Не удалось загрузить страницу входа"
                return False

            if clear_cookies:
                try:
                    self.context.clear_cookies()
                except Exception:
                    pass
                if not self._safe_get(self.login_url, max_retries=1):
                    self.last_login_error = "Не удалось перезагрузить страницу входа"
                    return False

            page_error = self._login_page_error()
            if page_error:
                self.last_login_error = page_error
                return False

            if "sign_in" not in (self.page.url or ""):
                if self._check_mmotop_ban():
                    self.last_login_error = "account_banned"
                    return False
                self._set_stage("authenticated")
                return True

            # Проверяем, что страница входа реально прогрузилась (поле email есть)
            if self.page.locator("#user_email").count() == 0:
                self.last_login_error = "Прокси не загрузил страницу входа (слабый прокси)"
                return False

            self._set_stage("login_form")
            try:
                email_field = self.page.locator("#user_email").first
                email_field.wait_for(state="visible", timeout=30000)
            except Exception:
                self.last_login_error = LOGIN_FORM_TIMEOUT
                return False

            email_field.fill("")
            email_field.type(email, delay=50)

            try:
                pass_field = self.page.locator("#user_password").first
                pass_field.wait_for(state="visible", timeout=5000)
            except Exception:
                self.last_login_error = "Поле пароля не найдено"
                return False

            pass_field.fill("")
            pass_field.type(password, delay=50)

            self._random_delay(3, 5)

            turnstile_present = self.page.locator(".cf-turnstile, .g-recaptcha, iframe[src*='challenges.cloudflare.com'], iframe[src*='turnstile']").count() > 0
            if turnstile_present:
                ts_status = vote_process.solve_turnstile(self.page, max_wait_sec=5)
                if ts_status.startswith("failed_"):
                    logger.warning(f"Turnstile при входе завершился со статусом: {ts_status}")

            try:
                self.page.locator("input[name='sign_in']").first.click()
            except Exception:
                self.last_login_error = "Кнопка входа не найдена"
                return False

            self._random_delay(5, 15)
            if "sign_in" in (self.page.url or ""):
                self.last_login_error = "Вход не удался"
                return False

            if self._check_mmotop_ban():
                self.last_login_error = "account_banned"
                return False

            self._set_stage("authenticated")
            return True
        except Exception as e:
            self.last_login_error = f"Ошибка входа: {str(e)[:120]}"
            return False

    def vote(self, nickname: str, take_screenshot: bool = False, is_final_attempt: bool = False) -> dict:
        result = {"success": False, "screenshot": "", "error": "", "stage": self.last_stage, "exit_ip": ""}
        try:
            # Шаг 1: Загрузили страницу голосования
            self._set_stage("vote_page")
            self.last_turnstile_error = ""
            logger.info("Шаг 1: Загружаем страницу голосования %s", self.server_url)
            if not self._safe_get(self.server_url, max_retries=3, delay_base=3):
                result["error"] = "Не удалось загрузить страницу голосования"
                return result

            try:
                self.page.locator(
                    ".Slider, input[value*='ПРОГОЛОСОВАТЬ'], #charname input, #countdown, .hasCountdown, .vote-timer"
                ).first.wait_for(state="attached", timeout=10000)
            except Exception:
                pass

            if self._check_mmotop_ban() or "/profile" in (self.page.url or ""):
                result["error"] = "account_banned" if self._check_mmotop_ban() else "account_not_activated"
                return result

            # Шаг 2: Проверили таймер. Если есть — пропустили.
            logger.info("Шаг 2: Проверка таймера «Уже голосовали»…")
            if vote_process.check_already_voted(self.page):
                logger.info("ℹ️ Таймер найден и виден. Уже голосовали. Пропускаем.")
                result.update(success=True, already_voted=True)
                return result

            feedback = self._vote_feedback()
            if "вы сможете проголосовать через" in feedback or ("вы уже голосовали сегодня" in feedback and "если вы уже голосовали сегодня" not in feedback):
                result.update(success=True, already_voted=True)
                return result

            # Проверяем, что страница голосования реально прогрузилась; при задержке SPA даём 1 мягкий повтор
            form_loc = self.page.locator(".Slider, .QapTcha, .new_vote, input[value*='ПРОГОЛОСОВАТЬ'], #charname input")
            if form_loc.count() == 0:
                if vote_process.check_already_voted(self.page):
                    result.update(success=True, already_voted=True)
                    return result
                self._safe_get(self.server_url, max_retries=1, delay_base=2)
                if vote_process.check_already_voted(self.page):
                    result.update(success=True, already_voted=True)
                    return result
                if form_loc.count() == 0:
                    result["error"] = "Страница голосования не загрузилась (прокси)"
                    return result

            max_vote_attempts = 3
            for vote_attempt in range(1, max_vote_attempts + 1):
                # Проверка таймера перед каждой попыткой — если уже голосовали, выходим с успехом.
                if vote_process.check_already_voted(self.page):
                    logger.info("ℹ️ Таймер найден перед попыткой %s. Уже голосовали. Выходим с успехом.", vote_attempt)
                    result.update(success=True, already_voted=True)
                    return result

                # При повторной попытке перезагружаем страницу, чтобы начать с чистого листа.
                if vote_attempt > 1:
                    logger.info(f"Попытка {vote_attempt}: перезагружаем страницу для чистого старта.")
                    reload_ok = False
                    for reload_retry in range(2):
                        try:
                            self.page.reload(wait_until="domcontentloaded", timeout=20000)
                            self.page.wait_for_timeout(3000)
                            reload_ok = True
                            break
                        except Exception as reload_err:
                            logger.warning(f"Reload {reload_retry + 1}/2 не удался: {reload_err}")
                            if reload_retry == 0:
                                if self._safe_get(self.server_url, max_retries=1, delay_base=2):
                                    reload_ok = True
                                    break
                    if not reload_ok:
                        result["error"] = "reload_failed"
                        self._mark_current_proxy_failed("reload_failed")
                        return result

                self._set_stage(f"vote_form_{vote_attempt}")

                logger.info("Ожидаем полной прогрузки страницы и виджета QapTcha перед шагом 3…")
                ready_state = self._wait_for_vote_form_ready(timeout_ms=15000)
                if ready_state == "cancelled":
                    result["error"] = "Отменено пользователем"
                    return result
                if ready_state == "already_voted" or vote_process.check_already_voted(self.page):
                    logger.info("ℹ️ Таймер найден после прогрузки страницы. Уже голосовали. Выходим с успехом.")
                    result.update(success=True, already_voted=True)
                    return result

                # Шаг 3: Сдвинули ползунок (QapTcha).
                logger.info("Шаг 3: Решение QapTcha (ползунок)…")
                if self._human_check_visible() or self.page.locator(".QapTcha, .Slider").count() > 0:
                    try:
                        qaptcha_ok = vote_process.solve_qaptcha(self.page)
                    except Exception as q_err:
                        logger.warning(f"Исключение на шаге 3 (QapTcha): {q_err}")
                        qaptcha_ok = False
                    if not qaptcha_ok:
                        qaptcha_in_dom = self.page.locator(".QapTcha, .Slider").count() > 0
                        if qaptcha_in_dom and not self._human_check_visible():
                            if vote_attempt < 2:
                                logger.warning("QapTcha в DOM, но не отрисован на попытке 1 — пробуем перезагрузить страницу…")
                                time.sleep(3)
                                continue
                            logger.warning("QapTcha в DOM, но не отрисован после повтора — прокси не прогрузил страницу")
                            self._mark_current_proxy_failed("qaptcha_not_rendered")
                            result["error"] = "qaptcha_not_rendered"
                            return result
                        result["error"] = VOTE_FORM_BLOCKED
                        if vote_attempt < max_vote_attempts:
                            time.sleep(10)
                            continue
                        return result

                # Шаг 4: Ввели ник.
                logger.info("Шаг 4: Ввод ника %s…", nickname)
                if not vote_process.fill_nickname(self.page, nickname):
                    result["error"] = VOTE_MANUAL_CHECK_REQUIRED if self._human_check_visible() else VOTE_FORM_BLOCKED
                    if vote_attempt < max_vote_attempts:
                        time.sleep(5)
                        continue
                    return result

                # Шаг 5: Проверили капчу Turnstile через state-machine.
                logger.info("Шаг 5: Проверка капчи Turnstile…")
                ts_status = vote_process.solve_turnstile(self.page)
                if not isinstance(ts_status, str):
                    logger.error(f"solve_turnstile вернул не строку: {type(ts_status)} = {ts_status!r}")
                    result["error"] = "turnstile_bad_return"
                    self.last_turnstile_error = result["error"]
                    return result
                if ts_status.startswith("failed_"):
                    result["error"] = f"turnstile_{ts_status}"
                    self.last_turnstile_error = result["error"]
                    if ts_status == "failed_not_rendered":
                        self._mark_current_proxy_failed(result["error"])
                    return result

                # Бронирование отправки непосредственно перед кликом «Проголосовать» (после успешной капчи).
                if self.before_submit:
                    try:
                        self.before_submit()
                    except Exception as e:
                        logger.warning(f"Отправка отменена проверкой before_submit: {e}")
                        result["error"] = str(e)
                        result["before_submit_aborted"] = True
                        return result

                # Шаг 6: Нажали "Проголосовать".
                self._set_stage("submit")
                logger.info("Шаг 6: Клик по кнопке «Проголосовать»…")

                # Шаг 7: Ожидание результата голосования (таймер или капча) внутри submit_vote.
                logger.info("Шаг 7: Ожидание результата голосования (до 15 сек)…")

                # Шаг 8: Проверили, появился ли таймер успешного голосования.
                logger.info("Шаг 8: Проверка результата голосования…")
                self._submit_started = True
                vote_ok, submit_err = vote_process.submit_vote(
                    self.page, server_url=self.server_url, turnstile_status=ts_status
                )
                if not vote_ok and submit_err in ("turnstile_appeared_late", "turnstile_missing", "button_not_found"):
                    # Клик отправки ещё не совершался — разрешаем безопасный ретрай формы
                    self._submit_started = False

                if vote_ok or vote_process.check_already_voted(self.page):
                    logger.info("✅ Голос засчитан! Таймер найден после клика.")
                    if take_screenshot:
                        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
                        filepath = os.path.join(SCREENSHOTS_DIR, f"success_{nickname[:20]}_{ts}.png")
                        os.makedirs(SCREENSHOTS_DIR, exist_ok=True)
                        self.page.screenshot(path=filepath)
                        result["screenshot"] = filepath
                    result["success"] = True
                    self._set_stage("submitted")
                    self.close()
                    return result

                if vote_attempt < max_vote_attempts:
                    logger.warning(
                        f"Голос не подтверждён (попытка {vote_attempt}/{max_vote_attempts}, reason={submit_err or 'unknown'}). Повтор..."
                    )
                    if submit_err != "turnstile_appeared_late":
                        self._safe_get(self.server_url, max_retries=2, delay_base=2)
                    time.sleep(3)
                    continue
                result["error"] = submit_err or VOTE_RESPONSE_UNKNOWN
                return result

            result["error"] = VOTE_RESPONSE_UNKNOWN
            return result
        except Exception as e:
            result["error"] = f"Vote process error: {str(e)[:200]}"
            return result

    def _wait_for_vote_form_ready(self, timeout_ms: int = 15000) -> str:
        """Дождаться полной прогрузки страницы голосования и появления ползунка QapTcha перед шагом 3."""
        try:
            self.page.wait_for_load_state("load", timeout=min(10000, timeout_ms))
        except Exception:
            pass

        deadline = time.monotonic() + (timeout_ms / 1000.0)
        start_time = time.monotonic()
        while time.monotonic() < deadline:
            if self._is_cancelled and self._is_cancelled():
                return "cancelled"
            if vote_process.check_already_voted(self.page):
                return "already_voted"

            try:
                slider = self.page.locator(".QapTcha .Slider, .Slider")
                if slider.count() > 0 and slider.first.is_visible():
                    box = slider.first.bounding_box()
                    if box and box.get("width", 0) > 0:
                        self.page.wait_for_timeout(400)
                        return "qaptcha"
            except Exception:
                pass

            try:
                solved = self.page.locator(".TxtStatus.dropSuccess .can-vote, .TxtStatus .can-vote")
                if solved.count() > 0 and solved.first.is_visible():
                    return "ready"
            except Exception:
                pass

            try:
                has_qaptcha_box = self.page.locator(".QapTcha").count() > 0
                if not has_qaptcha_box and (time.monotonic() - start_time) >= 1.5:
                    charname = self.page.locator("#charname input")
                    if charname.count() > 0 and charname.first.is_visible():
                        return "ready"
            except Exception:
                pass

            try:
                self.page.wait_for_timeout(400)
            except Exception:
                break

        if vote_process.check_already_voted(self.page):
            return "already_voted"
        return "timeout"

    def _vote_feedback(self) -> str:
        try:
            alerts = self.page.locator(".alert, .notice, .flash, .vote-timer").all()
            texts = []
            for el in alerts:
                try:
                    if el.is_visible():
                        texts.append(el.inner_text() or "")
                except Exception:
                    continue
            return " ".join(" ".join(t.casefold().split()) for t in texts)
        except Exception:
            return ""

    def _human_check_visible(self) -> bool:
        checks = ".QapTcha .Slider, .Slider, .cf-turnstile, .g-recaptcha, iframe[src*='challenges.cloudflare.com'], iframe[src*='turnstile']"
        try:
            locs = self.page.locator(checks).all()
            for el in locs:
                try:
                    if el.is_visible():
                        return True
                except Exception:
                    continue
        except Exception:
            pass
        return False

    def _capture_failure_screenshot(self, email: str = "") -> str:
        if not self.page:
            return ""
        try:
            os.makedirs(SCREENSHOTS_DIR, exist_ok=True)
            filepath = os.path.join(SCREENSHOTS_DIR, f"error_{self.last_stage}_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}.png")
            self.page.screenshot(path=filepath)
            return filepath
        except Exception:
            return ""

    def close(self):
        if self.page:
            try:
                self._register_owned_processes()
            except Exception:
                pass
        try:
            close_browser(self.playwright, self.context)
        except Exception:
            pass
        self.playwright = None
        self.context = None
        self.page = None
        self._release_browser_slot()
        self._unregister_owned_processes()
        self._cleanup_extension_dir()

    def _acquire_vote_proxy(self, is_cancelled=None, wait_timeout=None, force_wait=False) -> str:
        """Ищет рабочий прокси для аккаунта (в ручном запуске — с активным обновлением пула без откладывания)."""
        round_num = 1
        max_rounds = 0 if force_wait else config.PROXY_WAIT_MAX_ROUNDS
        effective_timeout = (
            wait_timeout if wait_timeout is not None
            else (0 if force_wait else getattr(config, "PROXY_WAIT_TIMEOUT_SECONDS", 120))
        )
        deadline = (
            time.monotonic() + float(effective_timeout)
            if effective_timeout is not None and float(effective_timeout) > 0
            else None
        )
        while True:
            if is_cancelled and is_cancelled():
                return ""
            if deadline is not None and time.monotonic() >= deadline:
                logger.warning(
                    "Истёк таймаут ожидания прокси (%s сек) для %s; передаём ход следующему аккаунту",
                    int(float(effective_timeout)), self.current_email or "аккаунта",
                )
                return ""

            budget_seconds = config.PROXY_SEARCH_TIMEOUT
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return ""
                budget_seconds = max(1.0, min(float(config.PROXY_SEARCH_TIMEOUT), remaining))

            with proxy_budget_scope(ProxyBudget(seconds=budget_seconds, cancelled=is_cancelled)):
                if force_wait:
                    found = resolve_and_verify_proxy(
                        "", force_check=True, claim_for_vote=True, force_refresh=(round_num >= 2)
                    )
                else:
                    found = resolve_and_verify_proxy("", force_check=True, claim_for_vote=True)
            if found:
                return found

            if is_cancelled and is_cancelled():
                return ""
            if not force_wait and not config.WAIT_FOR_PROXY_UNTIL_FOUND:
                return ""
            if max_rounds > 0 and round_num >= max_rounds:
                return ""
            if deadline is not None and time.monotonic() >= deadline:
                logger.warning(
                    "Истёк таймаут ожидания прокси (%s сек) для %s; передаём ход следующему аккаунту",
                    int(float(effective_timeout)), self.current_email or "аккаунта",
                )
                return ""

            pause_s = config.PROXY_RETRY_PAUSE_SECONDS
            if deadline is not None:
                remaining = int(max(0.0, deadline - time.monotonic()))
                if remaining <= 0:
                    logger.warning(
                        "Истёк таймаут ожидания прокси (%s сек) для %s; передаём ход следующему аккаунту",
                        int(float(effective_timeout)), self.current_email or "аккаунта",
                    )
                    return ""
                pause_s = min(pause_s, remaining)
            logger.warning(
                "Рабочий прокси для %s не найден (раунд %s); ждём %s сек и продолжаем поиск…",
                self.current_email or "аккаунта",
                round_num,
                pause_s,
            )
            for _ in range(pause_s):
                if is_cancelled and is_cancelled():
                    return ""
                if deadline is not None and time.monotonic() >= deadline:
                    return ""
                time.sleep(1)
            round_num += 1

    def run_account(self, email: str, password: str, nickname: str,
                    proxy: str = "", take_screenshot: bool = False,
                    force_proxy_check: bool = True, is_cancelled=None,
                    server_id: str = "", proxy_wait_timeout=None,
                    force_proxy_wait: bool = False) -> dict:
        self._submit_started = False
        self._voting_proxy = ''
        max_attempts = 3 if config.USE_PROXY else 1
        if server_id:
            self.set_server_id(server_id)
        failed_proxies_in_run = set()
        result = {"success": False, "screenshot": "", "error": ""}
        self._is_cancelled = is_cancelled
        self.current_email = email
        set_current_email(email)
        resolved_proxy = ""

        try:
            for attempt in range(max_attempts):
                if is_cancelled and is_cancelled():
                    result["error"] = "Отменено пользователем"
                    return result

                resolved_proxy = ""
                self.exit_ip = ""
                if config.USE_PROXY:
                    self._set_stage("proxy_check")

                    account_row = None
                    try:
                        conn = get_db()
                        row = conn.execute(
                            "SELECT id, proxy FROM accounts WHERE email=? AND deleted_at IS NULL",
                            (email,),
                        ).fetchone()
                        if row:
                            account_row = dict(row)
                    except Exception:
                        pass

                    # 1. Если у аккаунта уже есть привязанный HTTP/HTTPS/SOCKS5 прокси и он не падал в текущем запуске — пробуем его
                    used_pool_proxy = False
                    account_proxy = (account_row.get("proxy") or "").strip() if account_row else ""
                    if account_proxy and not parse_proxy(account_proxy):
                        logger.warning(f"Устаревший или неподдерживаемый формат прокси у {email}: {redact_proxy(account_proxy)}, очищаем")
                        try:
                            conn = get_db()
                            conn.execute("UPDATE accounts SET proxy='' WHERE id=? AND deleted_at IS NULL", (account_row["id"],))
                            conn.commit()
                        except Exception:
                            pass
                        account_proxy = ""

                    checked_ip = ""
                    if account_proxy and account_proxy not in failed_proxies_in_run:
                        budget = current_budget()
                        try:
                            verify_mm = bool(getattr(config, "PROXY_VERIFY_MMOTOP", True))
                            max_lat = int(getattr(config, "PROXY_MAX_LATENCY_MS", 5500))
                            if budget:
                                with budget.search():
                                    proxy_ok, _, checked_ip, _ = check_proxy(
                                        account_proxy, timeout=8, save_to_pool=False, update_db=False,
                                        verify_mmotop=verify_mm, max_latency_ms=max_lat,
                                    )
                            else:
                                proxy_ok, _, checked_ip, _ = check_proxy(
                                    account_proxy, timeout=8, save_to_pool=False, update_db=False,
                                    verify_mmotop=verify_mm, max_latency_ms=max_lat,
                                )
                        except ProxyBudgetExceeded:
                            if is_cancelled and is_cancelled():
                                result["error"] = "Отменено пользователем"
                                return result
                            logger.warning("Привязанный прокси не проверен из-за исчерпания бюджета, ищем другой")
                            proxy_ok = False
                        except Exception as e:
                            logger.warning(f"Привязанный прокси не прошел проверку: {e}, очищаем привязку и ищем новый")
                            proxy_ok = False

                        if proxy_ok:
                            resolved_proxy = account_proxy
                            logger.info(f"Используем привязанный прокси аккаунта: {redact_proxy(resolved_proxy)}")
                        else:
                            logger.warning(f"Привязанный прокси аккаунта не работает: {redact_proxy(account_proxy)}, очищаем привязку")
                            try:
                                conn = get_db()
                                conn.execute(
                                    "UPDATE accounts SET proxy=NULL WHERE id=? AND deleted_at IS NULL",
                                    (account_row["id"],),
                                )
                                conn.commit()
                            except Exception:
                                pass
                            try:
                                conn = get_db()
                                conn.execute("UPDATE proxies SET status='failed' WHERE proxy=?", (account_proxy,))
                                conn.commit()
                            except Exception:
                                pass
                            resolved_proxy = ""

                    # 2. Если у аккаунта нет прокси, старый не работает или не прошёл MMOTOP — берём (и при необходимости ждём пополнение) из пула
                    if not resolved_proxy:
                        if proxy_wait_timeout is not None or force_proxy_wait:
                            acquire_kwargs = {"is_cancelled": is_cancelled}
                            if proxy_wait_timeout is not None:
                                acquire_kwargs["wait_timeout"] = proxy_wait_timeout
                            if force_proxy_wait:
                                acquire_kwargs["force_wait"] = True
                            resolved_proxy = self._acquire_vote_proxy(**acquire_kwargs)
                        else:
                            resolved_proxy = self._acquire_vote_proxy(is_cancelled=is_cancelled)
                        if not resolved_proxy:
                            if is_cancelled and is_cancelled():
                                result["error"] = "Отменено пользователем"
                                return result
                            logger.error(f"Не найдено рабочих прокси для аккаунта {email} ({nickname}), ставим deferred=True")
                            result["error"] = "нет доступных рабочих прокси"
                            result['deferred'] = True
                            return result

                        used_pool_proxy = True
                        logger.info(f"Выбран прокси из пула для аккаунта {email}: {redact_proxy(resolved_proxy)} (закрепим после успеха)")

                    self.exit_ip = checked_ip or get_proxy_exit_ip(resolved_proxy)
                    self._voting_proxy = resolved_proxy

                try:
                    try:
                        self._create_browser(proxy=resolved_proxy or "", email=email)
                    except Exception as driver_error:
                        if config.USE_PERSISTENT_PROFILES and email and self._is_persistent_profile_error(driver_error):
                            self.close()
                            self._create_browser(proxy=resolved_proxy or "", email="", use_persistent_profile=False)
                        else:
                            raise

                    if not self.login(email, password, clear_cookies=(attempt > 0)):
                        login_err = self.last_login_error or "Login failed"
                        self._capture_failure_screenshot(email)
                        self.close()
                        if resolved_proxy:
                            failed_proxies_in_run.add(resolved_proxy)
                            try:
                                release_proxy(resolved_proxy)
                            except Exception:
                                pass
                            is_proxy_login_fail = (
                                self._should_mark_proxy_failed(login_err)
                                or login_err in (LOGIN_ACCESS_RESTRICTED, LOGIN_PAGE_MISSING, LOGIN_FORM_TIMEOUT)
                                or "страниц" in login_err.lower()
                            )
                            if is_proxy_login_fail:
                                try:
                                    conn = get_db()
                                    conn.execute("UPDATE accounts SET proxy=NULL WHERE email=? AND proxy=? AND deleted_at IS NULL", (email, resolved_proxy))
                                    row = conn.execute("SELECT id FROM proxies WHERE proxy=?", (resolved_proxy,)).fetchone()
                                    conn.commit()
                                    if row:
                                        update_proxy_status(row["id"], "failed")
                                except Exception:
                                    pass

                        if account_error_status(login_err):
                            result["error"] = login_err
                            return result

                        result["error"] = login_err
                        resolved_proxy = ""
                        continue

                    vote_res = self.vote(nickname, take_screenshot=take_screenshot, is_final_attempt=(attempt == max_attempts - 1))
                    if not vote_res["success"]:
                        vote_err = vote_res.get("error", "Vote failed")
                        vote_res["screenshot"] = self._capture_failure_screenshot(email)
                        self.close()
                        if resolved_proxy:
                            failed_proxies_in_run.add(resolved_proxy)
                            try:
                                release_proxy(resolved_proxy)
                            except Exception:
                                pass

                        vote_res["proxy"] = resolved_proxy
                        vote_res["exit_ip"] = self.exit_ip
                        vote_res["stage"] = self.last_stage

                        if vote_res.get("before_submit_aborted") or vote_res.get("uncertain"):
                            return vote_res
                        if vote_err in VOTE_FORM_STOPS and not self.last_turnstile_error:
                            return vote_res
                        if self.last_turnstile_error and resolved_proxy:
                            if self._is_captcha_only_error(self.last_turnstile_error):
                                logger.warning(
                                    f"Капча не пройдена через {redact_proxy(resolved_proxy)} ({self.last_turnstile_error}); "
                                    f"прокси остаётся working, пробуем другой прокси"
                                )
                            else:
                                logger.warning(f"Turnstile не прошёл через {redact_proxy(resolved_proxy)} ({self.last_turnstile_error}); пробуем другой прокси")
                                try:
                                    conn = get_db()
                                    conn.execute("UPDATE accounts SET proxy=NULL WHERE email=? AND proxy=? AND deleted_at IS NULL", (email, resolved_proxy))
                                    conn.execute("UPDATE proxies SET status='failed' WHERE proxy=?", (resolved_proxy,))
                                    conn.commit()
                                except Exception:
                                    pass
                        if account_error_status(vote_err):
                            result["error"] = vote_err
                            return result

                        result["error"] = vote_err
                        resolved_proxy = ""
                        continue

                    result = vote_res
                    result["proxy"] = resolved_proxy
                    result["exit_ip"] = self.exit_ip
                    result["stage"] = self.last_stage
                    if resolved_proxy and used_pool_proxy:
                        try:
                            conn = get_db()
                            conn.execute(
                                "UPDATE accounts SET proxy=? WHERE email=? AND deleted_at IS NULL",
                                (resolved_proxy, email),
                            )
                            conn.commit()
                            logger.info(f"Прокси {redact_proxy(resolved_proxy)} закреплён за аккаунтом {email} после успешного прохождения")
                        except Exception as bind_err:
                            logger.warning(f"Не удалось закрепить прокси за аккаунтом: {bind_err}")
                    if resolved_proxy and result.get("already_voted"):
                        try:
                            release_proxy(resolved_proxy)
                        except Exception:
                            pass

                    self.close()
                    return result

                except Exception as e:
                    run_err = f"Run error: {str(e)[:200]}"
                    self._capture_failure_screenshot(email)
                    self.close()
                    if resolved_proxy:
                        failed_proxies_in_run.add(resolved_proxy)
                        if not self._submit_started:
                            try:
                                release_proxy(resolved_proxy)
                            except Exception:
                                pass
                    result["error"] = run_err
                    result['uncertain'] = self._submit_started
                    result["stage"] = self.last_stage
                    result["exit_ip"] = self.exit_ip
                    resolved_proxy = ""
                    if result['uncertain'] or attempt == max_attempts - 1:
                        return result
                    continue
        except Exception as e:
            run_err = f"Outer run error: {str(e)[:200]}"
            self._capture_failure_screenshot(email)
            self.close()
            result["error"] = run_err
            result['uncertain'] = self._submit_started
            result["stage"] = self.last_stage
            result["exit_ip"] = self.exit_ip
            if resolved_proxy and not self._submit_started:
                try:
                    release_proxy(resolved_proxy)
                except Exception:
                    pass
        finally:
            set_current_email("")
        return result

    def run_all_active(
        self,
        is_cancelled=None,
        proxy_wait_timeout=None,
        max_fail_attempts=None,
        max_deferred_rounds=3,
    ) -> list:
        from db.models import get_active_accounts, get_now
        from services.vote_timing import window_closed
        from services.voting import VoteCarousel, run_vote

        started_day = get_now().date()
        if window_closed(started_day):
            return []
        accounts = get_active_accounts()
        if not accounts:
            return []

        effective_proxy_timeout = (
            proxy_wait_timeout
            if proxy_wait_timeout is not None
            else int(getattr(config, "PROXY_WAIT_TIMEOUT_SECONDS", 120))
        )
        carousel = VoteCarousel(
            accounts,
            max_fail_attempts=max_fail_attempts,
            max_deferred_rounds=max_deferred_rounds,
        )
        first_round = True
        while carousel.has_pending():
            if window_closed(started_day) or (is_cancelled and is_cancelled()):
                break
            account = carousel.pop_next()
            if account is None:
                break

            if not first_round:
                delay = random.randint(config.VOTE_DELAY_MIN, config.VOTE_DELAY_MAX)
                sleep_elapsed = 0
                while sleep_elapsed < delay:
                    if is_cancelled and is_cancelled():
                        break
                    time.sleep(1)
                    sleep_elapsed += 1
            first_round = False

            if is_cancelled and is_cancelled():
                break

            result = run_vote(account, is_cancelled, proxy_wait_timeout=effective_proxy_timeout)
            carousel.record_result(account, result, is_cancelled=is_cancelled)

        results = [
            {
                "email": acc["email"],
                "nickname": acc.get("nickname", ""),
                "success": res.get("success", False),
                "error": res.get("error", ""),
                "deferred": bool(res.get("deferred", False)),
                "quarantined": bool(res.get("quarantined", False)),
            }
            for acc, res in zip(
                [carousel._accounts[aid] for aid in carousel.accounts_order],
                carousel.ordered_results(),
            )
        ]

        if results:
            add_log(0, "vote_cycle_complete", f"Voted {sum(1 for r in results if r['success'])}/{len(results)} accounts")

        return results

    def _is_persistent_profile_error(self, error: Exception) -> bool:
        text = str(error).lower()
        return any(marker in text for marker in ("user data directory is already in use", "user-data-dir", "profile appears to be in use", "profile error"))
