import logging
import random
import time
from typing import Optional

from patchright.sync_api import Page

import config

logger = logging.getLogger("mmovote.vote_process")

TURNSTILE_IFRAME_SELECTOR = "iframe[src*='challenges.cloudflare.com'], iframe[src*='turnstile']"
TURNSTILE_CONTAINER_CB_SELECTOR = ".cf-turnstile input[type='checkbox'], .g-recaptcha input[type='checkbox']"
TURNSTILE_RESPONSE_SELECTOR = (
    "input[name='cf-turnstile-response'], input[name='g-recaptcha-response'], textarea[name='g-recaptcha-response']"
)
TURNSTILE_CHECKBOX_SELECTORS = (
    "input[type='checkbox']",
    ".cb-c",
    ".mark",
    "div[role='checkbox']",
    ".ctp-checkbox-label",
    "#challenge-stage",
)


def check_already_voted(page: Page) -> bool:
    """Возвращает True, если на странице есть таймер / сообщение о повторном голосовании."""
    try:
        selectors = "#countdown, .hasCountdown, .vote-timer, [class*='countdown'], [class*='timer']"
        elements = page.locator(selectors).all()
        for el in elements:
            try:
                if el.is_visible():
                    text = (el.inner_text() or "").strip()
                    if text and any(c.isdigit() for c in text):
                        return True
            except Exception:
                continue
    except Exception:
        pass

    try:
        content = (page.content() or "").lower()
        if "вы сможете голосовать через" in content or "вы уже голосовали сегодня" in content:
            return True
    except Exception:
        pass

    return False


def solve_qaptcha(page: Page) -> bool:
    """Решает QapTcha слайдер через Page.mouse (isTrusted: true)."""
    try:
        # Если уже решен — не тащим ползунок повторно.
        try:
            solved = page.locator(".TxtStatus.dropSuccess .can-vote, .TxtStatus .can-vote")
            if solved.count() > 0 and solved.first.is_visible():
                logger.info("QapTcha уже решен (видна надпись 'Можете голосовать'). Пропускаем.")
                return True
        except Exception:
            pass

        slider = page.locator(".Slider")
        if not slider.count():
            try:
                slider.first.wait_for(state="visible", timeout=5000)
            except Exception:
                pass
        if not slider.count():
            try:
                solved = page.locator(".TxtStatus.dropSuccess .can-vote, .TxtStatus .can-vote")
                if solved.count() > 0 and solved.first.is_visible():
                    return True
                if page.locator(".QapTcha").count() == 0:
                    charname = page.locator("#charname input")
                    if charname.count() > 0 and charname.first.is_visible():
                        return True
            except Exception:
                pass
            logger.warning("❌ QapTcha ползунок (.Slider) не загрузился на странице.")
            return False

        slider_handle = slider.first
        try:
            slider_handle.wait_for(state="visible", timeout=5000)
        except Exception:
            logger.warning("❌ QapTcha ползунок (.Slider) остался скрытым.")
            return False
        try:
            slider_handle.scroll_into_view_if_needed()
        except Exception:
            pass
        page.wait_for_timeout(800)

        try:
            bg = page.locator(".bgSlider").first
            bg_box = bg.bounding_box()
            handle_box = slider_handle.bounding_box()
            if bg_box and handle_box and bg_box.get("width", 0) > 0 and handle_box.get("width", 0) > 0:
                distance = max(bg_box["width"] - handle_box["width"], 80)
                start_x = handle_box["x"] + handle_box["width"] / 2
                start_y = handle_box["y"] + handle_box["height"] / 2
            else:
                distance = 300
                start_x = 500
                start_y = 400
        except Exception:
            distance = 300
            start_x = 500
            start_y = 400

        page.mouse.move(start_x, start_y)
        page.wait_for_timeout(random.randint(300, 700))
        page.mouse.down()

        steps = random.randint(8, 14)
        for i in range(1, steps + 1):
            progress = i / steps
            target_x = start_x + distance * progress
            jitter_y = random.uniform(-3, 3)
            page.mouse.move(target_x, start_y + jitter_y)
            page.wait_for_timeout(random.randint(40, 120))

        page.mouse.up()
        page.wait_for_timeout(random.randint(800, 1500))

        max_wait = 30
        elapsed = 0
        while elapsed < max_wait:
            try:
                solved = page.locator(".TxtStatus.dropSuccess .can-vote, .TxtStatus .can-vote")
                if solved.count() > 0 and solved.first.is_visible():
                    logger.info("✅ QapTcha slider solved!")
                    return True
                hidden = page.locator(".QapTcha input[type='hidden']").first
                if hidden.count():
                    value = hidden.get_attribute("value") or ""
                    if value.strip():
                        logger.info("✅ QapTcha slider solved!")
                        return True
            except Exception:
                pass
            page.wait_for_timeout(500)
            elapsed += 1

        return False
    except Exception as e:
        logger.error(f"Ошибка QapTcha: {e}")
        return False


def _read_turnstile_token(page: Page) -> str:
    """Читает токен Turnstile из cf-turnstile-response или g-recaptcha-response (compat=recaptcha)."""
    try:
        raw = page.evaluate(
            """() => {
                for (const name of ['cf-turnstile-response', 'g-recaptcha-response']) {
                    const els = document.getElementsByName(name);
                    for (const el of els) {
                        const val = (el && el.value ? String(el.value) : '').trim();
                        if (val) return val;
                    }
                }
                return '';
            }"""
        )
        return str(raw or "").strip()
    except Exception:
        return ""


def _safe_count(locator) -> int:
    """Безопасно получает количество элементов (совместимо с Playwright и MagicMock)."""
    try:
        cnt = locator.count()
        if isinstance(cnt, int):
            return cnt
        first_cnt = locator.first.count()
        return int(first_cnt) if isinstance(first_cnt, int) else 0
    except Exception:
        return 0


def _is_locator_rendered(locator) -> bool:
    """Проверяет, что элемент видим и имеет ненулевой bounding_box."""
    try:
        if not locator.is_visible():
            return False
    except Exception:
        pass
    try:
        box = locator.bounding_box()
    except Exception:
        return True
    if box is None:
        return False
    if isinstance(box, dict):
        return float(box.get("width", 0) or 0) > 0 and float(box.get("height", 0) or 0) > 0
    return True


def _has_turnstile_failure_banner(page: Page) -> bool:
    """Проверяет видимый текстовый баннер сбоя Turnstile на странице."""
    try:
        locs = page.locator("text=/сбой проверки/i").all()
        if locs:
            for el in locs:
                try:
                    if el.is_visible():
                        return True
                except Exception:
                    continue
            return False
    except Exception:
        pass
    return False


def _poll_turnstile_token(page: Page, wait_seconds: float, step_ms: int = 500, check_frame: bool = True) -> tuple[str, bool]:
    """Ждёт появления токена Turnstile шагами по step_ms. Возвращает (token, widget_failed)."""
    wait_sec = max(0.5, float(wait_seconds))
    step_sec = max(0.1, step_ms / 1000.0)
    max_steps = max(1, int(wait_sec / step_sec))
    deadline = time.monotonic() + wait_sec

    for _ in range(max_steps):
        if time.monotonic() >= deadline:
            break
        token = _read_turnstile_token(page)
        if token:
            return token, False
        if _has_turnstile_failure_banner(page):
            return "", True
        if check_frame:
            try:
                frame = page.frame_locator(TURNSTILE_IFRAME_SELECTOR).first
                fail_el = frame.locator("#fail-icon, .fail").first
                if _safe_count(fail_el) > 0 and fail_el.is_visible():
                    return "", True
            except Exception:
                pass
        page.wait_for_timeout(step_ms)

    return _read_turnstile_token(page), False


def _dismiss_page_overlays(page: Page) -> None:
    """Закрывает видимые баннеры/оверлеи на странице, которые могут перекрывать Turnstile."""
    overlay_selectors = (
        ".cookie-banner button",
        "[class*='cookie'] button",
        "#onetrust-accept-btn-handler",
        ".modal .close",
        "button[aria-label*='Close' i]",
        "button[aria-label*='Закрыть' i]",
    )
    for sel in overlay_selectors:
        try:
            loc = page.locator(sel)
            if _safe_count(loc) > 0 and loc.first.is_visible():
                loc.first.click(timeout=1500)
                page.wait_for_timeout(200)
        except Exception:
            continue


def _scroll_turnstile_into_center(page: Page, iframe_locator) -> None:
    """Скроллит Turnstile iframe ровно по центру экрана и делает паузу 550–950 мс."""
    scrolled = False
    try:
        iframe_locator.evaluate(
            "(el) => el.scrollIntoView({block: 'center', inline: 'center', behavior: 'instant'})"
        )
        scrolled = True
    except Exception:
        pass
    if not scrolled:
        try:
            iframe_locator.scroll_into_view_if_needed()
            scrolled = True
        except Exception:
            pass
    if not scrolled:
        try:
            page.evaluate(
                "() => { const el = document.querySelector(\"iframe[src*='challenges.cloudflare.com'], iframe[src*='turnstile']\"); "
                "if (el) el.scrollIntoView({block: 'center', inline: 'center'}); }"
            )
        except Exception:
            pass
    page.wait_for_timeout(random.randint(550, 950))


def _click_turnstile_widget(page: Page, iframe_locator, visible_wait_ms: Optional[int] = None) -> tuple[bool, bool, str]:
    """Наводит реальную мышь на видимый чекбокс внутри Turnstile iframe и кликает.

    Возвращает (clicked, checkbox_visible, selector).
    """
    wait_ms = int(visible_wait_ms if visible_wait_ms is not None else getattr(config, "TURNSTILE_VISIBLE_WAIT_MS", 8000))
    _dismiss_page_overlays(page)
    _scroll_turnstile_into_center(page, iframe_locator)

    frame = page.frame_locator(TURNSTILE_IFRAME_SELECTOR).first
    target = None
    used_selector = ""
    for sel in TURNSTILE_CHECKBOX_SELECTORS:
        loc = frame.locator(sel).first
        try:
            if _safe_count(loc) > 0 and loc.is_visible():
                target = loc
                used_selector = sel
                break
        except Exception:
            continue

    if target is None:
        try:
            checkbox = frame.locator(", ".join(TURNSTILE_CHECKBOX_SELECTORS)).first
            checkbox.wait_for(state="visible", timeout=wait_ms)
            if checkbox.is_visible():
                target = checkbox
                used_selector = "wait_for_checkbox"
        except Exception:
            return False, False, ""

    if target is None:
        return False, False, ""

    # Повторно центрируем после ожидания появления чекбокса и пересчитываем bounding_box с нуля
    _scroll_turnstile_into_center(page, iframe_locator)
    try:
        box = target.bounding_box()
    except Exception:
        box = None

    if box is None:
        return False, False, used_selector
    if isinstance(box, dict):
        if float(box.get("width", 0) or 0) <= 0 or float(box.get("height", 0) or 0) <= 0:
            return False, False, used_selector
        try:
            cx = box["x"] + min(max(box["width"] * 0.5, 10), max(box["width"] - 4, 10))
            cy = box["y"] + box["height"] * 0.5
            page.mouse.move(cx, cy, steps=5)
            page.wait_for_timeout(150)
            page.mouse.click(cx, cy)
            return True, True, used_selector
        except Exception:
            pass

    try:
        target.click(force=True, timeout=5000)
        return True, True, used_selector
    except Exception:
        return False, True, used_selector


def _click_iframe_box(page: Page, iframe_locator) -> bool:
    """Человекоподобный клик мышью по области чекбокса (или центру) cross-origin iframe Turnstile."""
    _dismiss_page_overlays(page)
    _scroll_turnstile_into_center(page, iframe_locator)
    try:
        # Координаты обязательно читаем заново после завершения скролла
        box = iframe_locator.bounding_box()
    except Exception:
        box = None
    if not isinstance(box, dict):
        return False
    width = float(box.get("width", 0) or 0)
    height = float(box.get("height", 0) or 0)
    if width <= 0 or height <= 0:
        return False

    # В стандартном виджете Turnstile (~300x65) чекбокс слева (~28-32px); в компактном — по центру
    offset_x = min(width * 0.5, 30.0) if width >= 80.0 else width * 0.5
    cx = float(box["x"]) + offset_x + random.uniform(-3.0, 3.0)
    cy = float(box["y"]) + height * 0.5 + random.uniform(-3.0, 3.0)

    start_x = max(1.0, cx - random.uniform(45.0, 110.0))
    start_y = max(1.0, cy + random.uniform(-25.0, 25.0))
    page.wait_for_timeout(random.randint(400, 900))
    page.mouse.move(start_x, start_y, steps=random.randint(4, 8))
    page.wait_for_timeout(random.randint(80, 180))
    page.mouse.move(cx, cy, steps=random.randint(8, 16))
    page.wait_for_timeout(random.randint(120, 260))
    page.mouse.click(cx, cy)
    return True


def solve_turnstile(page: Page, max_wait_sec: Optional[int] = None) -> str:
    """State-machine для Cloudflare Turnstile.

    Возвращает один из статусов:
      - 'already_solved': токен уже есть в форме
      - 'not_required': виджет не обнаружен (после ожидания 3 сек)
      - 'solved': чекбокс видим, клик выполнен, токен получен
      - 'solved_passive': чекбокс невидим (managed challenge), токен пришёл пассивно
      - 'failed_not_rendered': iframe есть в DOM, но невидим / нулевой box
      - 'failed_timeout': после клика по чекбоксу токен не появился вовремя
      - 'failed_passive': managed challenge, токен не появился за 15 сек
    """
    n_iframes = 0
    cb_visible = False
    token = ""
    used_selector = "-"

    def _finish(status: str) -> str:
        logger.info(
            f"Turnstile: iframes={n_iframes}, checkbox_visible={cb_visible}, "
            f"token={bool(token)}, selector={used_selector}, status={status}"
        )
        return status

    try:
        token_wait_ms = int(getattr(config, "TURNSTILE_TOKEN_WAIT_MS", 20000))
        visible_wait_ms = int(getattr(config, "TURNSTILE_VISIBLE_WAIT_MS", 8000))
        passive_wait_ms = int(getattr(config, "TURNSTILE_PASSIVE_WAIT_MS", 15000))

        click_wait_sec = (
            max(1.0, float(max_wait_sec))
            if max_wait_sec is not None
            else max(1.0, token_wait_ms / 1000.0)
        )
        passive_wait_sec = (
            max(1.0, float(min(max_wait_sec, passive_wait_ms / 1000.0)))
            if max_wait_sec is not None
            else max(1.0, passive_wait_ms / 1000.0)
        )

        # Состояние B: токен уже присутствует в форме
        token = _read_turnstile_token(page)
        if token:
            n_iframes = _safe_count(page.locator(TURNSTILE_IFRAME_SELECTOR))
            used_selector = "cf-turnstile-response"
            return _finish("already_solved")

        if _has_turnstile_failure_banner(page):
            used_selector = "failure_banner"
            return _finish("failed_timeout")

        iframe_all = page.locator(TURNSTILE_IFRAME_SELECTOR)
        direct_cb = page.locator(TURNSTILE_CONTAINER_CB_SELECTOR)
        resp_input = page.locator(TURNSTILE_RESPONSE_SELECTOR)

        n_iframes = _safe_count(iframe_all)
        n_direct_cb = _safe_count(direct_cb)
        has_resp_input = _safe_count(resp_input) > 0

        # Состояние A: виджета нет в DOM — ждём до 3 сек на случай догрузки SPA
        if n_iframes == 0 and n_direct_cb == 0:
            if not has_resp_input:
                page.wait_for_timeout(3000)
                n_iframes = _safe_count(iframe_all)
                n_direct_cb = _safe_count(direct_cb)
                has_resp_input = _safe_count(resp_input) > 0
            else:
                page.wait_for_timeout(3000)
                n_iframes = _safe_count(iframe_all)
                n_direct_cb = _safe_count(direct_cb)

            if n_iframes == 0 and n_direct_cb == 0:
                if has_resp_input:
                    token = _read_turnstile_token(page)
                    if token:
                        used_selector = "cf-turnstile-response"
                        return _finish("already_solved")
                return _finish("not_required")

        # Вариант с iframe Turnstile
        if n_iframes > 0:
            iframe_locator = iframe_all.first
            used_selector = TURNSTILE_IFRAME_SELECTOR

            # Состояние E: iframe присутствует в DOM, но не отрисован
            if not _is_locator_rendered(iframe_locator):
                return _finish("failed_not_rendered")

            clicked, cb_visible, clicked_sel = _click_turnstile_widget(
                page, iframe_locator, visible_wait_ms=visible_wait_ms
            )
            if clicked_sel:
                used_selector = clicked_sel

            if clicked:
                # Состояние C: видимый чекбокс нажат — ждём токен до click_wait_sec
                token, failed = _poll_turnstile_token(page, click_wait_sec, step_ms=500, check_frame=True)
                if token:
                    return _finish("solved")
                return _finish("failed_timeout")

            # Состояние D: iframe видим, чекбокс невидим (cross-origin / managed challenge)
            # 1) Сначала коротко ждём пассивно (вдруг токен выдастся сам)
            cb_visible = False
            initial_passive = min(5.0, passive_wait_sec)
            token, failed = _poll_turnstile_token(page, initial_passive, step_ms=500, check_frame=True)
            if token:
                return _finish("solved_passive")
            # 2) Если пассивно токен не пришёл — кликаем мышью по координатам видимого iframe
            if not failed and _click_iframe_box(page, iframe_locator):
                used_selector = "iframe_box_click"
            rem_passive = max(2.0, passive_wait_sec - initial_passive)
            token, failed = _poll_turnstile_token(page, rem_passive, step_ms=500, check_frame=True)
            if token:
                return _finish("solved_passive")
            return _finish("failed_passive")

        # Резервный вариант: прямой чекбокс .cf-turnstile без iframe
        cb_loc = direct_cb.first
        used_selector = ".cf-turnstile input[type='checkbox']"
        if not _is_locator_rendered(cb_loc):
            return _finish("failed_not_rendered")
        cb_visible = True
        try:
            cb_loc.click(force=True, timeout=5000)
        except Exception:
            pass
        token, _ = _poll_turnstile_token(page, click_wait_sec, step_ms=500, check_frame=False)
        if token:
            return _finish("solved")
        return _finish("failed_timeout")

    except Exception as e:
        logger.exception(f"solve_turnstile упал: {e}")
        try:
            return _finish("failed_timeout")
        except Exception:
            return "failed_timeout"


def fill_nickname(page: Page, nickname: str) -> bool:
    """Вводит никнейм в поле ввода с эмуляцией печати и повторными попытками."""
    # Если таймер уже отображается — голос уже засчитан, не ждем поле ввода.
    if check_already_voted(page):
        logger.info("ℹ️ Таймер найден перед вводом ника — голос уже засчитан.")
        return False

    # Ждем networkidle и появления поля ввода ника (после сдвига ползунка сайт показывает "Загрузка").
    try:
        page.wait_for_load_state("networkidle", timeout=15000)
    except Exception:
        pass

    try:
        page.locator("#charname input").wait_for(state="visible", timeout=15000)
    except Exception:
        # Поля нет — возможно всё ещё "Загрузка", пробуем общие селекторы
        pass

    selectors = "#charname input, .new_vote #charname input, input[name^='vote['], input[name*='charname']"
    for attempt in range(2):
        try:
            field = page.locator(selectors).first
            field.wait_for(state="visible", timeout=15000)

            # Если поле уже заполнено нужным ником — не вводим повторно.
            try:
                current_value = field.input_value() or ""
                if current_value.strip() == nickname:
                    logger.info(f"✅ Ник уже введен: {nickname}")
                    return True
            except Exception:
                pass

            field.scroll_into_view_if_needed()
            page.wait_for_timeout(500)
            field.click()
            page.wait_for_timeout(300)
            field.fill("")
            page.wait_for_timeout(200)
            field.type(nickname, delay=100)
            logger.info(f"✅ Nickname entered: {nickname}")

            # Ждем появления виджета Turnstile после ввода ника (до 10 сек)
            turnstile_ready = False
            for _ in range(10):
                try:
                    iframe_exists = page.locator("iframe[src*='challenges.cloudflare.com'], iframe[src*='turnstile']").count() > 0
                    checkbox_exists = page.locator(".cf-turnstile input[type='checkbox']").count() > 0
                    token_exists = page.evaluate("() => (document.getElementsByName('cf-turnstile-response')[0] || {}).value || ''") or ""
                    if iframe_exists or checkbox_exists or token_exists:
                        turnstile_ready = True
                        break
                except Exception:
                    pass
                page.wait_for_timeout(1000)

            if not turnstile_ready:
                logger.warning("⚠️ Виджет Turnstile не появился после ввода ника — продолжим без ожидания.")

            return True
        except Exception as e:
            logger.warning(f"Попытка {attempt + 1}/2 ввода ника не удалась: {e}")
            if attempt < 1:
                page.wait_for_timeout(1500)
            continue

    logger.error(f"Ошибка ввода ника после 2 попыток: {nickname}")
    return False


def submit_vote(page: Page, server_url: str = "", turnstile_status: str = "") -> tuple[bool, str]:
    """Кликает по кнопке отправки и проверяет результат. Возвращает (success, error_code)."""
    try:
        button_selectors = (
            ".new_vote input[type='submit'], .new_vote button[type='submit'], "
            "input[value*='ПРОГОЛОСОВАТЬ'], #new_vote input[type='submit']"
        )
        button = page.locator(button_selectors).first
        if not button.count():
            return False, "button_not_found"

        widget_count = _safe_count(page.locator(TURNSTILE_IFRAME_SELECTOR))
        token = _read_turnstile_token(page)

        if turnstile_status in ("solved", "solved_passive", "already_solved"):
            if not token:
                token, _ = _poll_turnstile_token(page, 10.0, step_ms=500, check_frame=False)
            if not token:
                logger.warning("❌ Нет токена Turnstile перед кликом — голос не пройдет.")
                return False, "turnstile_missing"
            logger.info("✅ Turnstile токен подтвержден перед кликом.")
        elif turnstile_status == "not_required":
            if widget_count > 0 and not token:
                logger.warning("⚠️ Виджет Turnstile появился после solve_turnstile — ждём токен до 5 сек…")
                token, _ = _poll_turnstile_token(page, 5.0, step_ms=500, check_frame=False)
                if not token:
                    logger.warning("❌ Поздний виджет Turnstile не выдал токен — отменяем клик.")
                    return False, "turnstile_appeared_late"
            elif widget_count == 0 and not token:
                logger.info("Turnstile не требуется — отправляем голос без токена.")
        else:
            # Старый вызов без явного turnstile_status: мягкая проверка 3 сек, или 5 сек если виджет уже в DOM
            if widget_count > 0 and not token:
                token, _ = _poll_turnstile_token(page, 5.0, step_ms=500, check_frame=False)
                if not token:
                    logger.warning("❌ Виджет Turnstile обнаружен без токена — отменяем клик.")
                    return False, "turnstile_appeared_late"
            elif not token:
                token, _ = _poll_turnstile_token(page, 3.0, step_ms=1000, check_frame=False)
                if not token and _safe_count(page.locator(TURNSTILE_IFRAME_SELECTOR)) > 0:
                    token, _ = _poll_turnstile_token(page, 5.0, step_ms=500, check_frame=False)
                    if not token:
                        logger.warning("❌ Поздний виджет Turnstile без токена — отменяем клик.")
                        return False, "turnstile_appeared_late"

        # Ждем, пока разблокируется кнопка.
        try:
            button.wait_for(state="visible", timeout=10000)
            page.wait_for_timeout(1000)
        except Exception as e:
            logger.warning(f"Кнопка 'Проголосовать' не стала активной: {e}")

        try:
            button.scroll_into_view_if_needed()
        except Exception:
            pass

        page.wait_for_timeout(500)

        logger.info("Шаг 6: Клик по кнопке «Проголосовать»…")
        button.click()

        # Ждем 5 секунд после клика
        page.wait_for_timeout(5000)

        # Если перекинуло на главную страницу — возвращаемся на страницу голосования
        current_url = page.url or ""
        if "/votes/new" not in current_url:
            target_url = server_url or f"{config.MMOTOP_URL}/servers/{config.SERVER_ID}/votes/new"
            logger.info("Переадресовано на главную — возвращаемся на страницу голосования…")
            try:
                page.goto(target_url, wait_until="domcontentloaded", timeout=15000)
                page.wait_for_timeout(3000)
            except Exception as nav_err:
                logger.warning(f"Не удалось вернуться на страницу голосования: {nav_err}")

        # Проверяем таймер «Вы сможете проголосовать через»
        if check_already_voted(page):
            logger.info("✅ Голос засчитан! Таймер найден.")
            return True, ""

        # Если снова появился ползунок — голос не прошел
        try:
            if page.locator(".Slider").count() > 0 and page.locator(".Slider").first.is_visible():
                logger.warning("❌ Ползунок QapTcha вернулся — голос не засчитан.")
                return False, "slider_returned"
        except Exception:
            pass

        logger.warning("Голос не подтвержден, таймер не появился.")
        return False, "vote_not_confirmed"
    except Exception as e:
        logger.error(f"Ошибка отправки голоса: {e}")
        return False, f"submit_error: {str(e)[:120]}"


def check_vote_in_lk(page: Page, nickname: str) -> bool:
    """Проверяет наличие голоса за сегодня в личном кабинете."""
    from db.models import get_now
    today = get_now().strftime("%d-%m-%Y")
    logger.info(f"Проверка ЛК: ищем голос за {today} для ника {nickname}")
    try:
        page.goto("https://all.mmotop.ru/users/votes", wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(5000)

        # Находим таблицу с голосами
        table = page.locator("table.table.table-condensed.vote-table")
        if table.count() == 0:
            logger.warning("Таблица голосов не найдена в ЛК")
            return False

        tbody = table.locator("tbody")
        if tbody.count() == 0:
            logger.warning("tbody не найден в таблице голосов")
            return False

        rows = tbody.locator("tr")
        row_count = rows.count()

        for i in range(row_count):
            try:
                row = rows.nth(i)
                cells = row.locator("td")
                cell_count = cells.count()
                if cell_count < 3:
                    continue

                first_td = (cells.nth(0).inner_text() or "").strip()
                third_td = (cells.nth(2).inner_text() or "").strip()

                if today in first_td and nickname in third_td:
                    logger.info(f"✅ Голос найден в ЛК: дата={first_td}, ник={third_td}")
                    return True
            except Exception:
                continue

        logger.warning(f"Голос за сегодня ({today}) не найден в ЛК")
        return False
    except Exception as e:
        logger.error(f"Ошибка проверки ЛК: {e}")
        return False
