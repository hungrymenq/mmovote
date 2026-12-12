"""
Promo Voter Engine — Core automation for forms.yandex.ru / docs.google.com/forms (Patchright)
Fills promo code and character nickname into promo forms.
"""
import concurrent.futures
import hashlib
import logging
import os
import random
import re
import time
from datetime import datetime
from typing import List, Optional

import config
from db.models import close_db, save_promo_history
from engine.browser_factory import create_browser
from engine.voter import VoteEngine

logger = logging.getLogger("mmovote.promo_voter")

SCREENSHOTS_DIR = "screenshots"
FORM_HEADING_NUMBER = re.compile(r"\b(?:промокод|форма)\s*(?:№|#)\s*([1-5])(?!\d)", re.IGNORECASE)
PROMO_TEXT_FIELDS = "input:not([type]), input[type='text'], input[type='search'], textarea"


class PromoVoterEngine(VoteEngine):
    """Manages the promo code submit process via Patchright Chromium."""

    def __init__(self, driver_id: int = 0):
        super().__init__()
        self.driver_id = driver_id
        self._prewarmed_forms = set()
        self.current_tab_index = None

    def _create_driver(self):
        """Create a clean local Patchright browser instance."""
        if self.page is not None:
            return self.page
        self._acquire_browser_slot()
        try:
            self.playwright, self.context, self.page = create_browser(
                proxy=None,
                headless=config.HEADLESS,
                viewport={"width": 1280, "height": 720},
                chromium_path=config.CHROMIUM_PATH,
                user_data_dir=None,
            )
            self._register_owned_processes()
        except Exception:
            self.close_driver()
            raise
        return self.page

    def close_driver(self):
        """Общий безопасный жизненный цикл с VoteEngine."""
        VoteEngine.close(self)
        self._prewarmed_forms.clear()

    def prewarm_forms(self, forms: List[tuple]):
        """Pre-warm browser by loading all form URLs."""
        if not self.page:
            self._create_driver()

        for form_idx, _promo, link in forms:
            if link in self._prewarmed_forms:
                continue
            try:
                logger.info(f'[Браузер {self.driver_id}] Подготовка формы {form_idx + 1}: {link[:60]}...')
                self.page.goto(link, wait_until="domcontentloaded", timeout=30000)
                time.sleep(random.uniform(0.5, 1.0))
                self._prewarmed_forms.add(link)
            except Exception as e:
                logger.warning(f'[Браузер {self.driver_id}] Ошибка подготовки формы {form_idx + 1}: {e}')

    def _random_delay(self, min_s: float = 1.0, max_s: float = 2.0):
        """Human-like random delay."""
        time.sleep(random.uniform(min_s, max_s))

    def _detect_form_number(self) -> Optional[int]:
        """Берёт номер из видимого заголовка, затем из заголовка вкладки."""
        if not self.page:
            return None
        selectors = (
            "h1, h2, [role='heading']",
            "[class*='header'], [class*='title']",
        )
        for selector in selectors:
            numbers = set()
            try:
                locs = self.page.locator(selector)
                for idx in range(locs.count()):
                    el = locs.nth(idx)
                    try:
                        if not el.is_visible():
                            continue
                        text = el.inner_text() or ""
                    except Exception:
                        continue
                    for number in FORM_HEADING_NUMBER.findall(text):
                        numbers.add(int(number))
            except Exception:
                continue
            if numbers:
                return next(iter(numbers)) if len(numbers) == 1 else None
        try:
            title = self.page.title() or ""
        except Exception:
            title = ""
        match = FORM_HEADING_NUMBER.search(title) if isinstance(title, str) else None
        return int(match.group(1)) if match else None

    def _visible_text_fields(self) -> list:
        """Вернуть видимые и активные текстовые поля текущей страницы."""
        if not self.page:
            return []
        fields = []
        locs = self.page.locator(PROMO_TEXT_FIELDS)
        for idx in range(locs.count()):
            el = locs.nth(idx)
            try:
                if el.is_visible() and el.is_enabled():
                    fields.append(el)
            except Exception:
                continue
        return fields

    def inspect_promo_form(self, link, candidates):
        """Читает заголовок и проверяет опубликованные строки на копии поля без отправки."""
        from utils.discord_parser import LINK_PATTERN
        if not self.page:
            self._create_driver()
        self.page.goto(link, wait_until="domcontentloaded", timeout=30000)
        if not LINK_PATTERN.fullmatch(self.page.url or ""):
            raise ValueError("Ссылка ведёт за пределы поддерживаемых форм")
        timeout = min(15, max(5, int(config.SELENIUM_TIMEOUT)))

        deadline = time.monotonic() + timeout
        number = None
        first_field = None
        while time.monotonic() < deadline:
            number = self._detect_form_number()
            fields = self._visible_text_fields()
            if number and len(fields) >= 2:
                first_field = fields[0]
                break
            self.page.wait_for_timeout(300)

        if not first_field:
            raise TimeoutError("Не удалось дождаться заголовка и полей формы промокода")

        rules = first_field.evaluate(
            """field => {
                const attrs = ['pattern', 'minlength', 'maxlength'];
                return Object.fromEntries(attrs.filter(name => field.hasAttribute(name))
                    .map(name => [name, field.getAttribute(name)]));
            }"""
        )
        return number, self.validate_promo_candidates(rules, candidates), rules

    def validate_promo_candidates(self, rules, candidates):
        """Проверяет известные коды в отдельном поле без загрузки адреса формы."""
        if not rules:
            return candidates
        if not self.page:
            self._create_driver()
        return self.page.evaluate(
            """([rules, candidates]) => {
                const copy = document.createElement('input');
                for (const name of ['pattern', 'minlength', 'maxlength']) {
                    if (Object.hasOwn(rules, name)) copy.setAttribute(name, rules[name]);
                }
                return candidates.filter(code => {
                    copy.value = code;
                    return copy.value === code && copy.validity.valid
                        && (copy.minLength < 0 || code.length >= copy.minLength)
                        && (copy.maxLength < 0 || code.length <= copy.maxLength);
                });
            }""",
            [rules, candidates],
        )

    def _try_click_refill_button(self) -> bool:
        """Если форма открылась на странице результата, нажать «Заполнить ещё»."""
        if not self.page:
            return False
        refill_selectors = (
            "xpath=//a[contains(., 'Заполнить еще') or contains(., 'Заполнить ещё') or contains(., 'Отправить еще') or contains(., 'Отправить ещё')]",
            "xpath=//button[contains(., 'Заполнить еще') or contains(., 'Заполнить ещё') or contains(., 'Отправить еще') or contains(., 'Отправить ещё')]",
            "xpath=//span[contains(., 'Заполнить еще') or contains(., 'Заполнить ещё')]",
        )
        for sel in refill_selectors:
            try:
                locs = self.page.locator(sel)
                for idx in range(locs.count()):
                    btn = locs.nth(idx)
                    if btn.is_visible() and btn.is_enabled():
                        btn.scroll_into_view_if_needed()
                        btn.click()
                        self.page.wait_for_timeout(400)
                        logger.info(f'[Браузер {self.driver_id}] Нажата кнопка «Заполнить ещё»')
                        return True
            except Exception:
                continue
        return False

    def submit_promo(self, nick: str, promo: str, link: str, tab_index: int, check_cache=None) -> dict:
        """
        Submits one promo code for one nickname to the Yandex Form link.
        Field order: first promo code, second nickname.
        """
        result = {"success": False, "screenshot": "", "error": ""}
        task = None
        send_started = False

        if check_cache and check_cache(nick, tab_index):
            logger.info(f'[Браузер {self.driver_id}] Промокод {promo} (форма {tab_index + 1}) для {nick} уже отправлен; повтор пропущен.')
            result["success"] = True
            result["error"] = "already_submitted"
            return result

        from db.models import get_db
        existing = get_db().execute(
            "SELECT status FROM promo_history WHERE nick=? AND tab_index=? AND promo=? "
            "AND status IN ('success','uncertain') ORDER BY id DESC LIMIT 1",
            (nick, tab_index, promo),
        ).fetchone()
        if existing:
            result['success'] = existing['status'] == 'success'
            result['uncertain'] = not result['success']
            result['error'] = 'already_submitted' if result['success'] else 'Предыдущая отправка требует ручной проверки'
            return result

        try:
            if not self.page:
                self._create_driver()
            logger.info(f'[Браузер {self.driver_id}] Переход на форму: {link} для персонажа {nick}')

            try:
                if "yandex" in (self.page.url or ""):
                    self.page.evaluate("() => { window.localStorage.clear(); window.sessionStorage.clear(); }")
                if self.context:
                    self.context.clear_cookies()
            except Exception:
                pass

            reloaded_via_refill = False
            current_base = (self.page.url or "").split("#", 1)[0].rstrip("/")
            target_base = (link or "").split("#", 1)[0].rstrip("/")
            if current_base and current_base == target_base:
                reloaded_via_refill = self._try_click_refill_button()
                if reloaded_via_refill and len(self._visible_text_fields()) < 2:
                    refill_deadline = time.monotonic() + 3.0
                    while time.monotonic() < refill_deadline and len(self._visible_text_fields()) < 2:
                        self.page.wait_for_timeout(200)
                    if len(self._visible_text_fields()) < 2:
                        reloaded_via_refill = False

            if not reloaded_via_refill:
                self.page.goto(link, wait_until="domcontentloaded", timeout=30000)
                self._try_click_refill_button()
            self.current_tab_index = tab_index
            self._random_delay(0.05, 0.1)

            from utils.discord_parser import LINK_PATTERN
            if LINK_PATTERN.fullmatch(link) and not LINK_PATTERN.fullmatch(self.page.url or ""):
                result["error"] = "Данные не соответствуют формату: ссылка открыла другой сайт. Отправка отменена."
                return result

            detected_num = self._detect_form_number()
            if detected_num is None and LINK_PATTERN.fullmatch(link):
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    detected_num = self._detect_form_number()
                    if detected_num is not None:
                        break
                    self.page.wait_for_timeout(300)
                if detected_num is None:
                    result["error"] = "Данные не соответствуют формату: номер формы не прочитан. Отправка отменена."
                    return result
            if detected_num is not None and detected_num != tab_index + 1:
                result["error"] = (
                    f"Данные не соответствуют формату: ожидалась форма №{tab_index + 1}, "
                    f"открылась №{detected_num}. Отправка отменена."
                )
                logger.warning(result["error"])
                return result

            from db.runtime import claim_task, begin_send, finish_task
            nick_row = get_db().execute('SELECT id FROM promo_nicks WHERE nick=?', (nick,)).fetchone()
            if not nick_row:
                raise RuntimeError('Персонаж не найден в базе; отправка отменена')
            code_hash = hashlib.sha256(promo.encode('utf-8')).hexdigest()
            task_key = f"promo:{nick_row['id']}:{tab_index}:{code_hash}"
            task = claim_task(
                task_key, 'promo', nick_row['id'],
                {'nick': nick, 'tab_index': tab_index, 'promo': promo, 'link': link},
            )
            if not task:
                state = get_db().execute(
                    'SELECT state FROM task_queue WHERE task_key=?', (task_key,)
                ).fetchone()['state']
                result['success'] = state == 'completed'
                result['uncertain'] = state in ('sending', 'uncertain', 'running')
                result['error'] = 'already_submitted' if result['success'] else 'Отправка занята или отложена; требуется проверка'
                return result

            form_wait_timeout = min(max(int(config.SELENIUM_TIMEOUT), 5), 60)
            deadline = time.monotonic() + form_wait_timeout
            visible_inputs = []
            while time.monotonic() < deadline:
                inputs = self.page.locator("input, textarea")
                visible_inputs = []
                for idx in range(inputs.count()):
                    el = inputs.nth(idx)
                    try:
                        if el.is_visible():
                            visible_inputs.append(el)
                    except Exception:
                        continue
                if len(visible_inputs) >= 2:
                    break
                self.page.wait_for_timeout(300)

            if len(visible_inputs) < 2:
                raise Exception(f"Найдено только {len(visible_inputs)} видимых полей ввода (ожидалось 2+)")

            # Порядок полей: сначала Промокод, затем Ник.
            promo_field = visible_inputs[0]
            nick_field = visible_inputs[1]

            promo_field.scroll_into_view_if_needed()
            self._random_delay(0.1, 0.2)
            promo_field.fill("")
            promo_field.type(promo, delay=30)

            nick_field.scroll_into_view_if_needed()
            self._random_delay(0.1, 0.2)
            nick_field.fill("")
            nick_field.type(nick, delay=30)

            self._random_delay(0.1, 0.2)
            promo_valid = promo_field.evaluate("el => el.validity ? el.validity.valid : true")
            nick_valid = nick_field.evaluate("el => el.validity ? el.validity.valid : true")
            if promo_valid is False or nick_valid is False:
                raise ValueError("Данные не соответствуют формату: браузер отклонил заполненные поля до отправки")

            submit_selectors = [
                "xpath=//button[contains(@class, 'button') and (contains(text(), 'Отправить') or contains(text(), 'отправить'))]",
                "xpath=//button[contains(text(), 'Отправить') or contains(text(), 'отправить')]",
                "xpath=//span[contains(text(), 'Отправить') or contains(text(), 'отправить')]",
                "xpath=//button[normalize-space(.)='Тык']",
                "input[type='submit']",
                "button[type='submit']",
            ]

            submit_clicked = False
            for sel in submit_selectors:
                locs = self.page.locator(sel)
                for idx in range(locs.count()):
                    btn = locs.nth(idx)
                    try:
                        if btn.is_visible() and btn.is_enabled():
                            begin_send(task['id'])
                            send_started = True
                            btn.scroll_into_view_if_needed()
                            btn.click()
                            submit_clicked = True
                            logger.info(f'[Браузер {self.driver_id}] Кнопка отправки нажата для {nick}')
                            break
                    except Exception:
                        continue
                if submit_clicked:
                    break

            if not submit_clicked:
                raise Exception("Кнопка отправки не найдена или неактивна")

            result_markers = (
                "ответ записан",
                "спасибо",
                "форма отправлена",
                "ответ успешно отправлен",
                "данные не соответствуют формату",
                "не все поля заполнены верно",
            )
            result_timeout = max(5, min(int(config.SELENIUM_TIMEOUT), 30))
            res_deadline = time.monotonic() + result_timeout
            page_text = ""
            matched_result = False
            while time.monotonic() < res_deadline:
                try:
                    page_text = (self.page.content() or "").lower()
                    if any(marker in page_text for marker in result_markers):
                        matched_result = True
                        break
                except Exception:
                    pass
                self.page.wait_for_timeout(400)

            if not matched_result:
                logger.warning(
                    f'[Браузер {self.driver_id}] Страница результата не появилась за {result_timeout} секунд'
                )
                try:
                    page_text = (self.page.content() or "").lower()
                except Exception:
                    page_text = ""

            if "данные не соответствуют формату" in page_text:
                raise Exception("Данные не соответствуют формату")
            elif "не все поля заполнены верно" in page_text:
                raise Exception("Не все поля заполнены верно")

            if (
                "ответ записан" in page_text
                or "спасибо" in page_text
                or "форма отправлена" in page_text
                or "ответ успешно отправлен" in page_text
            ):
                result["success"] = True
                logger.info(f'[Браузер {self.driver_id}] ✅ Промокод {promo} успешно отправлен для {nick}!')
            else:
                result["success"] = False
                result["error"] = "Страница подтверждения не найдена (возможно, сабмит не прошёл или нужна капча)"
                result["uncertain"] = True
                logger.warning(
                    f'[Браузер {self.driver_id}] ❌ Промокод {promo} для {nick}: страница подтверждения не найдена'
                )

            status = "success" if result["success"] else ("uncertain" if result.get("uncertain") else "failed")
            save_promo_history(nick, tab_index, promo, link, status, result["error"])
            finish_task(task['id'], 'completed' if result['success'] else 'uncertain', result['error'])

        except Exception as e:
            error_msg = str(e)
            logger.error(f'[Браузер {self.driver_id}] Ошибка отправки промокода на {link} для {nick}: {error_msg}')
            result["error"] = error_msg
            validation_error = any(
                marker in error_msg.lower()
                for marker in ('данные не соответствуют формату', 'не все поля заполнены верно')
            )
            result['success'] = False
            result['uncertain'] = send_started and not validation_error

            try:
                save_promo_history(
                    nick, tab_index, promo, link,
                    'uncertain' if result['uncertain'] else 'failed', error_msg,
                )
            except Exception as history_ex:
                logger.warning(f'[Браузер {self.driver_id}] Не удалось записать ошибку в историю: {history_ex}')
            if task:
                from db.runtime import finish_task
                finish_task(task['id'], 'uncertain' if result['uncertain'] else 'failed', error_msg)

            try:
                os.makedirs(SCREENSHOTS_DIR, exist_ok=True)
                ts = datetime.now().strftime("%Y%m%d_%H%M%S")
                nick_tag = hashlib.sha256((nick or "unknown").encode("utf-8")).hexdigest()[:10]
                filename = f"promo_err_{self.driver_id}_{tab_index+1}_{nick_tag}_{ts}.png"
                filepath = os.path.join(SCREENSHOTS_DIR, filename)
                if self.page:
                    self.page.screenshot(path=filepath)
                    result["screenshot"] = filepath
                    logger.info(f'[Браузер {self.driver_id}] Скриншот сохранён: {filepath}')
            except Exception as se:
                logger.warning(f'[Браузер {self.driver_id}] Не удалось сохранить скриншот: {se}')

            try:
                self.close_driver()
            except Exception as close_ex:
                logger.warning(f'[Браузер {self.driver_id}] Не удалось закрыть браузер после ошибки: {close_ex}')

        result["detected_index"] = tab_index
        return result


class MultiPromoVoterEngine:
    """Manages multiple PromoVoterEngine instances, each pinned to its own OS thread for Patchright."""

    def __init__(self, num_drivers: int = 3):
        self.num_drivers = max(1, num_drivers)
        self.engines = [PromoVoterEngine(i) for i in range(self.num_drivers)]
        # Sync Patchright привязан к потоку создания (greenlet), поэтому у каждого браузера ровно 1 поток.
        self._executors = [
            concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"promo_browser_{i}")
            for i in range(self.num_drivers)
        ]

    def prewarm_all(self, forms: List[tuple]):
        """Pre-warm all engines with all forms on their own dedicated threads."""
        futures = [
            executor.submit(engine.prewarm_forms, forms)
            for executor, engine in zip(self._executors, self.engines)
        ]
        for fut in futures:
            fut.result()

    def prewarm_forms(self, forms: List[tuple]):
        """Compatibility wrapper so single-browser callers run on the pinned owner thread."""
        return self.prewarm_all(forms)

    def submit_promo(self, nick: str, promo: str, link: str, tab_index: int, check_cache=None) -> dict:
        """Submit one promo on the dedicated pinned browser thread."""
        return self._executors[0].submit(
            self.engines[0].submit_promo,
            nick, promo, link, tab_index, check_cache,
        ).result()

    def close_driver(self):
        """Compatibility wrapper matching PromoVoterEngine.close_driver."""
        return self.close_all()

    def close_all(self):
        """Close all drivers on their owning threads and shut down executors."""
        def _close(engine):
            try:
                engine.close_driver()
            finally:
                close_db()

        futures = []
        for executor, engine in zip(self._executors, self.engines):
            try:
                futures.append(executor.submit(_close, engine))
            except RuntimeError:
                pass
        for fut in futures:
            try:
                fut.result(timeout=15)
            except Exception:
                pass
        for executor in self._executors:
            executor.shutdown(wait=True)

    def submit_batch(self, nicks: List[str], promo: str, link: str, tab_index: int, check_cache=None) -> List[dict]:
        """Submit promo for multiple nicks in parallel across dedicated single-thread executors."""
        futures = [
            self._executors[idx % self.num_drivers].submit(
                self.engines[idx % self.num_drivers].submit_promo,
                nick, promo, link, tab_index, check_cache,
            )
            for idx, nick in enumerate(nicks)
        ]
        return [fut.result() for fut in futures]


def create_engine(num_drivers: int = 1) -> MultiPromoVoterEngine:
    """Factory function returning a thread-pinned single or multi-driver engine."""
    num_drivers = min(max(1, num_drivers), config.MAX_CONCURRENT_VOTES)
    return MultiPromoVoterEngine(num_drivers)
