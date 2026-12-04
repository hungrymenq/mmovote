"""
Promo Voter Engine — Core automation for forms.yandex.ru
Fills promo code and character nickname into Yandex Forms.
"""
import os
import time
import random
import logging
import hashlib
import re
from datetime import datetime
from typing import Optional, List

from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import TimeoutException, NoSuchElementException

import config
from db.models import save_promo_history
from engine.voter import VoteEngine

logger = logging.getLogger("mmovote.promo_voter")

SCREENSHOTS_DIR = "screenshots"
FORM_HEADING_NUMBER = re.compile(r"\b(?:промокод|форма)\s*(?:№|#)\s*([1-5])(?!\d)", re.IGNORECASE)
PROMO_TEXT_FIELDS = "input:not([type]), input[type='text'], input[type='search'], textarea"


class PromoVoterEngine(VoteEngine):
    """Manages the promo code submit process via local Chromium"""

    def __init__(self, driver_id: int = 0):
        super().__init__()
        self.driver_id = driver_id
        self._prewarmed_forms = set()  # Track which forms are pre-warmed
        self.current_tab_index = None

    def _create_driver(self):
        """Create a clean local browser instance using standard webdriver.Chrome"""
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

        if config.HEADLESS:
            chrome_options.add_argument("--headless=new")
        chrome_options.add_argument("--no-sandbox")
        chrome_options.add_argument("--disable-gpu")
        chrome_options.add_argument("--disable-dev-shm-usage")
        # НЕ используем 'eager' — Яндекс Формы — SPA на React, поля появляются
        # только после полной загрузки JS-бандла. С 'normal' driver.get() ждёт load event.
        # Также не используем --disable-images, так как это ломает рендеринг SPA и SmartCaptcha
        chrome_options.add_argument("--no-first-run")
        chrome_options.add_argument("--no-default-browser-check")
        chrome_options.add_argument("--window-size=1280,720")
        chrome_options.add_argument(
            "--user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
        )

        chrome_options.add_argument("--js-flags=--max-old-space-size=256")
        chrome_options.add_argument("--disable-extensions")
        chrome_options.add_argument("--disable-default-apps")
        # НЕ используем --disable-background-networking — он блокирует XHR/fetch-запросы
        # React-приложения Яндекс Форм, из-за чего форма зависает на спиннере загрузки.
        chrome_options.add_argument("--disable-sync")
        chrome_options.add_argument("--disable-backgrounding-occluded-windows")
        chrome_options.add_argument("--disable-ipc-flooding-protection")
        chrome_options.add_argument("--disable-breakpad")
        chrome_options.add_argument("--mute-audio")
        chrome_options.add_argument("--disable-software-rasterizer")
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
            "autofill.credit_card_enabled": False
        }
        chrome_options.add_experimental_option("prefs", prefs)

        chrome_options.add_argument("--disable-blink-features=AutomationControlled")
        chrome_options.add_experimental_option("excludeSwitches", ["enable-automation"])
        chrome_options.add_experimental_option("useAutomationExtension", False)

        chrome_options.add_argument("--lang=ru")
        chrome_options.add_argument("--accept-lang=ru-RU,ru;q=0.9,en-US;q=0.8")

        # Set binary location
        if os.path.exists(termux_chrome):
            logger.info(f'[Браузер {self.driver_id}] Системный Chromium: {termux_chrome}')
            chrome_options.binary_location = termux_chrome
        elif config.CHROMIUM_PATH:
            chrome_options.binary_location = config.CHROMIUM_PATH

        # Service with driver
        if os.path.exists(termux_driver):
            logger.info(f'[Браузер {self.driver_id}] Системный ChromeDriver: {termux_driver}')
            service = Service(executable_path=termux_driver)
        else:
            service = Service()

        self._acquire_browser_slot()
        self._service = service
        try:
            driver = webdriver.Chrome(service=service, options=chrome_options)
            self.driver = driver
            self._register_owned_processes()
        except Exception:
            self._register_owned_processes()
            self.close_driver()
            raise

        try:
            driver.set_page_load_timeout(30)
            driver.set_script_timeout(15)
        except Exception as te:
            logger.warning(f'[Браузер {self.driver_id}] Не удалось задать таймауты, можно продолжить: {te}')

        driver.set_window_size(1280, 720)
        return driver

    def close_driver(self):
        """Общий безопасный жизненный цикл с VoteEngine."""
        VoteEngine.close(self)
        self._prewarmed_forms.clear()

    def prewarm_forms(self, forms: List[tuple]):
        """
        Pre-warm browser by loading all form URLs.
        forms = list of (form_idx, promo, link)
        """
        if not self.driver:
            self._create_driver()
        
        for form_idx, promo, link in forms:
            if link in self._prewarmed_forms:
                continue
            try:
                logger.info(f'[Браузер {self.driver_id}] Подготовка формы {form_idx + 1}: {link[:60]}...')
                self.driver.get(link)
                time.sleep(random.uniform(0.5, 1.0))
                self._prewarmed_forms.add(link)
            except Exception as e:
                logger.warning(f'[Браузер {self.driver_id}] Ошибка подготовки формы {form_idx + 1}: {e}')

    def _random_delay(self, min_s: float = 1.0, max_s: float = 2.0):
        """Human-like random delay"""
        time.sleep(random.uniform(min_s, max_s))

    def _detect_form_number(self) -> Optional[int]:
        """Берёт номер из видимого заголовка, затем из заголовка вкладки."""
        if not self.driver:
            return None
        selectors = (
            "h1, h2, [role='heading']",
            "[class*='header'], [class*='title']",
        )
        for selector in selectors:
            numbers = {
                int(number)
                for heading in self.driver.find_elements(By.CSS_SELECTOR, selector)
                if heading.is_displayed() and isinstance(heading.text, str)
                for number in FORM_HEADING_NUMBER.findall(heading.text)
            }
            if numbers:
                return next(iter(numbers)) if len(numbers) == 1 else None
        title = self.driver.title
        match = FORM_HEADING_NUMBER.search(title) if isinstance(title, str) else None
        return int(match.group(1)) if match else None

    def inspect_promo_form(self, link, candidates):
        """Читает заголовок и проверяет опубликованные строки на копии поля без отправки."""
        from utils.discord_parser import LINK_PATTERN
        if not self.driver:
            self._create_driver()
        self.driver.get(link)
        if not LINK_PATTERN.fullmatch(self.driver.current_url):
            raise ValueError("Ссылка ведёт за пределы поддерживаемых форм")
        timeout = min(15, max(5, int(config.SELENIUM_TIMEOUT)))

        def get_form(driver):
            number = self._detect_form_number()
            fields = [field for field in driver.find_elements(By.CSS_SELECTOR, PROMO_TEXT_FIELDS)
                      if field.is_displayed() and field.is_enabled()]
            return (number, fields[0]) if number and len(fields) >= 2 else False

        number, field = WebDriverWait(self.driver, timeout).until(get_form)
        rules = self.driver.execute_script(
            """
            const field = arguments[0];
            const attrs = ['pattern', 'minlength', 'maxlength'];
            return Object.fromEntries(attrs.filter(name => field.hasAttribute(name))
                .map(name => [name, field.getAttribute(name)]));
            """,
            field,
        )
        return number, self.validate_promo_candidates(rules, candidates), rules

    def validate_promo_candidates(self, rules, candidates):
        """Проверяет известные коды в отдельном поле без загрузки адреса формы."""
        if not rules:
            return candidates
        if not self.driver:
            self._create_driver()
        return self.driver.execute_script(
            """
            const copy = document.createElement('input');
            for (const name of ['pattern', 'minlength', 'maxlength']) {
                if (Object.hasOwn(arguments[0], name)) copy.setAttribute(name, arguments[0][name]);
            }
            return arguments[1].filter(code => {
                copy.value = code;
                return copy.value === code && copy.validity.valid
                    && (copy.minLength < 0 || code.length >= copy.minLength)
                    && (copy.maxLength < 0 || code.length <= copy.maxLength);
            });
            """,
            rules, candidates,
        )

    def submit_promo(self, nick: str, promo: str, link: str, tab_index: int, check_cache=None) -> dict:
        """
        Submits one promo code for one nickname to the Yandex Form link.
        Saves result to DB, returns status/error dict.
        
        Args:
            check_cache: Optional callable(nick, tab_index) -> bool to check if already submitted
        """
        result = {"success": False, "screenshot": "", "error": ""}
        task = None
        send_started = False

        # Check cache first if provided
        if check_cache and check_cache(nick, tab_index):
            logger.info(f'[Браузер {self.driver_id}] Промокод {promo} (форма {tab_index + 1}) для {nick} уже отправлен; повтор пропущен.')
            result["success"] = True
            result["error"] = "already_submitted"
            return result

        from db.models import get_db
        existing = get_db().execute("SELECT status FROM promo_history WHERE nick=? AND tab_index=? AND promo=? "
                                    "AND status IN ('success','uncertain') ORDER BY id DESC LIMIT 1", (nick, tab_index, promo)).fetchone()
        if existing:
            result['success'] = existing['status'] == 'success'
            result['uncertain'] = not result['success']
            result['error'] = 'already_submitted' if result['success'] else 'Предыдущая отправка требует ручной проверки'
            return result

        try:
            if not self.driver:
                self._create_driver()
            logger.info(f'[Браузер {self.driver_id}] Переход на форму: {link} для персонажа {nick}')
            
            # Clear localStorage and sessionStorage to prevent Yandex Forms from keeping old success page state
            try:
                if "yandex" in self.driver.current_url:
                    self.driver.execute_script("window.localStorage.clear(); window.sessionStorage.clear();")
            except Exception:
                pass
                
            self.driver.get(link)
            self.current_tab_index = tab_index
            self._random_delay(0.05, 0.1)

            from utils.discord_parser import LINK_PATTERN
            if LINK_PATTERN.fullmatch(link) and not LINK_PATTERN.fullmatch(self.driver.current_url):
                result["error"] = "Данные не соответствуют формату: ссылка открыла другой сайт. Отправка отменена."
                return result

            # При расхождении номера не подменяем код прямо перед отправкой.
            detected_num = self._detect_form_number()
            if detected_num is None and LINK_PATTERN.fullmatch(link):
                try:
                    detected_num = WebDriverWait(self.driver, 10).until(lambda _: self._detect_form_number())
                except TimeoutException:
                    result["error"] = "Данные не соответствуют формату: номер формы не прочитан. Отправка отменена."
                    return result
            if detected_num is not None and detected_num != tab_index + 1:
                result["error"] = (
                    f"Данные не соответствуют формату: ожидалась форма №{tab_index + 1}, "
                    f"открылась №{detected_num}. Отправка отменена."
                )
                logger.warning(result["error"])
                return result

            from db.models import get_db
            from db.runtime import claim_task, begin_send, finish_task
            nick_row = get_db().execute('SELECT id FROM promo_nicks WHERE nick=?', (nick,)).fetchone()
            if not nick_row:
                raise RuntimeError('Персонаж не найден в базе; отправка отменена')
            code_hash = hashlib.sha256(promo.encode('utf-8')).hexdigest()
            task = claim_task(f"promo:{nick_row['id']}:{tab_index}:{code_hash}", 'promo', nick_row['id'],
                              {'nick': nick, 'tab_index': tab_index, 'promo': promo, 'link': link})
            if not task:
                state = get_db().execute('SELECT state FROM task_queue WHERE task_key=?',
                                          (f"promo:{nick_row['id']}:{tab_index}:{code_hash}",)).fetchone()['state']
                result['success'] = state == 'completed'
                result['uncertain'] = state in ('sending','uncertain','running')
                result['error'] = 'already_submitted' if result['success'] else 'Отправка занята или отложена; требуется проверка'
                return result
            # Ждём появления хотя бы одного поля ввода (React рендерит асинхронно)
            # Таймаут 30 сек — страховка от медленной сети
            FORM_WAIT_TIMEOUT = min(max(int(config.SELENIUM_TIMEOUT), 5), 60)
            try:
                WebDriverWait(self.driver, FORM_WAIT_TIMEOUT).until(
                    EC.presence_of_element_located((
                        By.CSS_SELECTOR,
                        "input, textarea"
                    ))
                )
            except TimeoutException:
                raise Exception(f"Поля ввода формы не появились за {FORM_WAIT_TIMEOUT} секунд (страница не загрузилась)")

            # Дополнительно проверяем что полей хотя бы 2 и они видны
            start_wait = time.time()
            visible_inputs = []
            while time.time() - start_wait < 10:
                inputs = self.driver.find_elements(By.CSS_SELECTOR, "input, textarea")
                visible_inputs = [inp for inp in inputs if inp.is_displayed()]
                if len(visible_inputs) >= 2:
                    break
                time.sleep(0.3)

            if len(visible_inputs) < 2:
                # Расширенный поиск через XPath
                inputs = self.driver.find_elements(By.XPATH, "//input | //textarea")
                visible_inputs = [inp for inp in inputs if inp.is_displayed()]

            if len(visible_inputs) < 2:
                raise Exception(f"Найдено только {len(visible_inputs)} видимых полей ввода (ожидалось 2+)")

            # Visible inputs mapping:
            # First is Promo code
            promo_field = visible_inputs[0]
            # Second is Nickname
            nick_field = visible_inputs[1]

            # Fill promo code
            self.driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", promo_field)
            self._random_delay(0.1, 0.2)
            promo_field.clear()
            promo_field.send_keys(promo)

            # Fill nickname
            self.driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", nick_field)
            self._random_delay(0.1, 0.2)
            nick_field.clear()
            nick_field.send_keys(nick)

            self._random_delay(0.1, 0.2)
            form_valid = self.driver.execute_script(
                "return arguments[0].validity.valid && arguments[1].validity.valid;",
                promo_field, nick_field,
            )
            if form_valid is False:
                raise ValueError("Данные не соответствуют формату: браузер отклонил заполненные поля до отправки")

            # Find and click submit button
            submit_selectors = [
                "//button[contains(@class, 'button') and (contains(text(), 'Отправить') or contains(text(), 'отправить'))]",
                "//button[contains(text(), 'Отправить') or contains(text(), 'отправить')]",
                "//span[contains(text(), 'Отправить') or contains(text(), 'отправить')]",
                "//button[normalize-space(.)='Тык']",
                "//input[@type='submit']",
                "//button[@type='submit']"
            ]

            submit_clicked = False
            for sel in submit_selectors:
                try:
                    btn = self.driver.find_element(By.XPATH, sel)
                    if btn.is_displayed() and btn.is_enabled():
                        begin_send(task['id'])
                        send_started = True
                        self.driver.execute_script("arguments[0].click();", btn)
                        submit_clicked = True
                        logger.info(f'[Браузер {self.driver_id}] Кнопка отправки нажата для {nick}')
                        break
                except NoSuchElementException:
                    continue

            if not submit_clicked:
                raise Exception("Кнопка отправки не найдена или неактивна")

            # Ждём конкретный текст результата вместо фиксированной короткой паузы.
            result_markers = (
                "ответ записан",
                "спасибо",
                "форма отправлена",
                "ответ успешно отправлен",
                "данные не соответствуют формату",
                "не все поля заполнены верно",
            )
            result_timeout = max(5, min(int(config.SELENIUM_TIMEOUT), 30))
            try:
                WebDriverWait(self.driver, result_timeout).until(
                    lambda driver: any(
                        marker in (driver.page_source or "").lower()
                        for marker in result_markers
                    )
                )
            except TimeoutException:
                logger.warning(
                    f'[Браузер {self.driver_id}] Страница результата не появилась за {result_timeout} секунд'
                )

            # Check for success/failure
            page_text = self.driver.page_source.lower()

            # Check for known validation errors
            if "данные не соответствуют формату" in page_text:
                raise Exception("Данные не соответствуют формату")
            elif "не все поля заполнены верно" in page_text:
                raise Exception("Не все поля заполнены верно")

            if "ответ записан" in page_text or "спасибо" in page_text or "форма отправлена" in page_text or "ответ успешно отправлен" in page_text:
                result["success"] = True
                logger.info(f'[Браузер {self.driver_id}] ✅ Промокод {promo} успешно отправлен для {nick}!')
            else:
                # Success page text not matched - likely form submission failed or page didn't load properly
                result["success"] = False
                result["error"] = "Страница подтверждения не найдена (возможно, сабмит не прошёл или нужен капча)"
                # Клик уже выполнен: повторная отправка может создать дубликат.
                # Сохраняем неопределённый результат и оставляем его для ручной проверки.
                result["uncertain"] = True
                logger.warning(f'[Браузер {self.driver_id}] ❌ Промокод {promo} для {nick}: страница подтверждения не найдена; фрагмент страницы: {page_text[:200]}')

            status = "success" if result["success"] else ("uncertain" if result.get("uncertain") else "failed")
            save_promo_history(nick, tab_index, promo, link, status, result["error"])
            finish_task(task['id'], 'completed' if result['success'] else 'uncertain', result['error'])

        except Exception as e:
            error_msg = str(e)
            logger.error(f'[Браузер {self.driver_id}] Ошибка отправки промокода на {link} для {nick}: {error_msg}')
            result["error"] = error_msg
            validation_error = any(marker in error_msg.lower() for marker in ('данные не соответствуют формату', 'не все поля заполнены верно'))
            result['success'] = False
            result['uncertain'] = send_started and not validation_error

            try:
                save_promo_history(nick, tab_index, promo, link, 'uncertain' if result['uncertain'] else 'failed', error_msg)
            except Exception as history_ex:
                logger.warning(f'[Браузер {self.driver_id}] Не удалось записать ошибку в историю: {history_ex}')
            if task:
                finish_task(task['id'], 'uncertain' if result['uncertain'] else 'failed', error_msg)

            # Save screenshot only on error for debugging
            try:
                os.makedirs(SCREENSHOTS_DIR, exist_ok=True)
                ts = datetime.now().strftime("%Y%m%d_%H%M%S")
                nick_tag = hashlib.sha256((nick or "unknown").encode("utf-8")).hexdigest()[:10]
                filename = f"promo_err_{self.driver_id}_{tab_index+1}_{nick_tag}_{ts}.png"
                filepath = os.path.join(SCREENSHOTS_DIR, filename)
                if self.driver:
                    self.driver.save_screenshot(filepath)
                    result["screenshot"] = filepath
                    logger.info(f'[Браузер {self.driver_id}] Скриншот сохранён: {filepath}')
            except Exception as se:
                logger.warning(f'[Браузер {self.driver_id}] Не удалось сохранить скриншот: {se}')

            # Close driver on error to avoid cascade failures on dead sessions
            try:
                self.close_driver()
            except Exception as close_ex:
                logger.warning(f'[Браузер {self.driver_id}] Не удалось закрыть браузер после ошибки: {close_ex}')

        result["detected_index"] = tab_index
        return result


class MultiPromoVoterEngine:
    """Manages multiple PromoVoterEngine instances for parallel processing"""

    def __init__(self, num_drivers: int = 3):
        self.num_drivers = num_drivers
        self.engines = [PromoVoterEngine(i) for i in range(num_drivers)]
        self._lock = None  # Will be set if needed for thread safety

    def prewarm_all(self, forms: List[tuple]):
        """Pre-warm all engines with all forms"""
        for engine in self.engines:
            engine.prewarm_forms(forms)

    def close_all(self):
        """Close all drivers"""
        for engine in self.engines:
            engine.close_driver()

    def submit_batch(self, nicks: List[str], promo: str, link: str, tab_index: int, check_cache=None) -> List[dict]:
        """
        Submit promo for multiple nicks in parallel across available engines.
        Returns list of results in same order as nicks.
        """
        import concurrent.futures
        import threading
        
        results = [None] * len(nicks)
        lock = threading.Lock()
        
        def submit_one(idx, nick):
            # Round-robin assign to engines
            engine = self.engines[idx % self.num_drivers]
            res = engine.submit_promo(nick, promo, link, tab_index, check_cache)
            with lock:
                results[idx] = res
        
        with concurrent.futures.ThreadPoolExecutor(max_workers=self.num_drivers) as executor:
            futures = [executor.submit(submit_one, i, nick) for i, nick in enumerate(nicks)]
            concurrent.futures.wait(futures)
        
        return results


def create_engine(num_drivers: int = 1) -> PromoVoterEngine | MultiPromoVoterEngine:
    """Factory function to create single or multi-driver engine"""
    num_drivers = min(num_drivers, config.MAX_CONCURRENT_VOTES)
    if num_drivers <= 1:
        return PromoVoterEngine()
    return MultiPromoVoterEngine(num_drivers)
