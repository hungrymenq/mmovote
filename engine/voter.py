"""
Vote Engine — Core automation for all.mmotop.ru

Handles:
- Login with email/password
- QapTcha jQuery slider (drag right)
- Cloudflare Turnstile checkbox (click when present)
- Fill nickname, submit vote
- Screenshot proof
- Logout
"""
import os
import time
import random
import logging
from datetime import datetime
from typing import Optional

from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import TimeoutException, NoSuchElementException

import config
from db.models import add_log


logger = logging.getLogger("mmovote.engine")

SCREENSHOTS_DIR = "screenshots"


class VoteEngine:
    """Manages the voting process for one account at a time"""

    def __init__(self, server_id: str = ""):
        self.driver: Optional[Driver] = None
        self.server_id = str(server_id or config.SERVER_ID)
        self.server_url = f"{config.MMOTOP_URL}/servers/{self.server_id}/votes/new"
        self.login_url = f"{config.MMOTOP_URL}/users/sign_in"
        self.last_login_error = ""
        self._ext_dir = None

    def set_server_id(self, server_id: str = ""):
        self.server_id = str(server_id or config.SERVER_ID)
        self.server_url = f"{config.MMOTOP_URL}/servers/{self.server_id}/votes/new"

    def _should_mark_proxy_failed(self, error: str) -> bool:
        lower = (error or "").lower()
        account_or_form_errors = (
            "account_not_activated",
            "qaptcha",
            "turnstile",
            "could not fill nickname",
            "could not click vote button",
            "уже голосовал",
            "не удалось подтвердить голос",
        )
        return not any(marker in lower for marker in account_or_form_errors)

    def _create_driver(self, proxy: str = "", email: str = ""):
        """Create a stealth browser instance using standard webdriver.Chrome (no SeleniumBase — Termux ARM64 incompatible)"""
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

        # MUST use headless=new — X11 doesn't work on Termux Chromium 148 ARM64
        headless_flag = "--headless=new" if config.HEADLESS else "--headless=false"
        chrome_options.add_argument(headless_flag)
        chrome_options.add_argument("--no-sandbox")
        chrome_options.add_argument("--disable-gpu")
        chrome_options.add_argument("--disable-dev-shm-usage")
        chrome_options.add_argument("--no-first-run")
        chrome_options.add_argument("--no-default-browser-check")
        chrome_options.add_argument("--window-size=1280,720")
        chrome_options.add_argument(
            "--user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
        )
        
        # Memory and process optimizations to prevent OOM crashes inside Docker
        chrome_options.add_argument("--js-flags=--max-old-space-size=256")
        chrome_options.add_argument("--disable-default-apps")
        chrome_options.add_argument("--disable-background-networking")
        chrome_options.add_argument("--disable-sync")
        chrome_options.add_argument("--disable-renderer-backgrounding")
        chrome_options.add_argument("--disable-background-timer-throttling")
        chrome_options.add_argument("--mute-audio")

        # Stealth: hide automation from Cloudflare
        chrome_options.add_argument("--disable-blink-features=AutomationControlled")
        chrome_options.add_experimental_option("excludeSwitches", ["enable-automation"])
        chrome_options.add_experimental_option("useAutomationExtension", False)

        # Lang / locale
        chrome_options.add_argument("--lang=ru")
        chrome_options.add_argument("--accept-lang=ru-RU,ru;q=0.9,en-US;q=0.8")

        # Network Optimization: HTTP/2 & Keep-Alive connection reuse
        chrome_options.add_argument("--enable-features=NetworkServiceInProcess2")
        chrome_options.add_argument("--disable-features=NetworkService")
        chrome_options.add_argument("--max-connections-per-host=8")
        chrome_options.add_argument("--socket-reuse-policy=HARD")

        # Persistent profile directory if enabled
        if config.USE_PERSISTENT_PROFILES and email:
            safe = email.replace("@", "_at_").replace(".", "_")
            user_data_dir = os.path.join(config.PROFILES_DIR, safe)
            os.makedirs(user_data_dir, exist_ok=True)
            chrome_options.add_argument(f"--user-data-dir={user_data_dir}")
            logger.info(f"Using persistent Chromium profile for {email} in {user_data_dir}")

        # Proxy handling
        if proxy and "@" in proxy:
            # Authenticated proxy — inject MV3 extension for auto-auth
            try:
                import uuid
                ext_id = uuid.uuid4().hex[:8]
                ext_dir = os.path.abspath(os.path.join("downloaded_files", f"proxy_auth_ext_{ext_id}"))
                self._ext_dir = ext_dir
                os.makedirs(ext_dir, exist_ok=True)

                # Parse proxy string: [scheme://]user:pass@host:port
                auth_part = proxy.split("://")[1].split("@")[0] if "://" in proxy else proxy.split("@")[0]
                proxy_user, proxy_pass = auth_part.split(":", 1)
                rest = proxy.split("@")[1]
                proxy_host, proxy_port = rest.rsplit(":", 1)

                manifest = {
                    "version": "1.0.0",
                    "manifest_version": 3,
                    "name": "Proxy Auth",
                    "permissions": ["proxy", "webRequest", "webRequestAuthProvider"],
                    "host_permissions": ["<all_urls>"],
                    "background": {"service_worker": "background.js"},
                }
                import json
                with open(os.path.join(ext_dir, "manifest.json"), "w") as f:
                    json.dump(manifest, f)

                bg_js = (
                    'var config = {\n'
                    '    mode: "fixed_servers",\n'
                    '    rules: {\n'
                    '        singleProxy: {\n'
                    f'            scheme: "http",\n'
                    f'            host: "{proxy_host}",\n'
                    f'            port: parseInt("{proxy_port}")\n'
                    '        }\n'
                    '    }\n'
                    '};\n'
                    'chrome.proxy.settings.set({value: config, scope: "regular"}, function() {});\n'
                    'chrome.webRequest.onAuthRequired.addListener(\n'
                    '    function(details, callbackFn) {\n'
                    '        callbackFn({\n'
                    '            authCredentials: {\n'
                    f'                username: "{proxy_user}",\n'
                    f'                password: "{proxy_pass}"\n'
                    '            }\n'
                    '        });\n'
                    '    },\n'
                    '    {urls: ["<all_urls>"]},\n'
                    '    ["asyncBlocking"]\n'
                    ');\n'
                )
                with open(os.path.join(ext_dir, "background.js"), "w") as f:
                    f.write(bg_js)

                chrome_options.add_argument(f"--load-extension={ext_dir}")
                logger.info(f"Added proxy auth extension (MV3) for authenticated proxy in {ext_dir}")
            except Exception as ext_ex:
                logger.warning(f"Failed to create proxy auth extension: {ext_ex}")
                # Fallback: use proxy-server with auth in URL (won't auto-auth but may prompt)
                chrome_options.add_argument(f"--proxy-server={proxy}")
        elif proxy:
            chrome_options.add_argument(f"--proxy-server={proxy}")

        # Set binary location
        if os.path.exists(termux_chrome):
            logger.info(f"Using system chromium: {termux_chrome}")
            chrome_options.binary_location = termux_chrome
        elif config.CHROMIUM_PATH:
            chrome_options.binary_location = config.CHROMIUM_PATH

        # Service with driver
        if os.path.exists(termux_driver):
            logger.info(f"Using system chromedriver: {termux_driver}")
            service = Service(executable_path=termux_driver)
        else:
            service = Service()

        driver = webdriver.Chrome(service=service, options=chrome_options)
        self.driver = driver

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
            logger.warning(f"CDP stealth failed (non-fatal): {cdpe}")

        # 1.1 — explicit timeouts: page load 60s, scripts 30s
        try:
            driver.set_page_load_timeout(60)
            driver.set_script_timeout(30)
        except Exception as te:
            logger.warning(f"Failed to set timeouts (non-fatal): {te}")

        driver.set_window_size(1280, 720)
        return driver

    def _safe_get(self, url, max_retries=3, delay_base=2):
        """Navigate to a URL with retries on network/502/503/504/Cloudflare block errors"""
        for attempt in range(max_retries):
            # 1.2 — check cancellation at the start of every retry iteration
            if getattr(self, "_is_cancelled", None) and self._is_cancelled():
                logger.info(f"Safe-get cancelled by user before attempt {attempt + 1}")
                return False
            try:
                logger.info(f"Navigating to {url} (attempt {attempt + 1}/{max_retries})...")
                self.driver.get(url)
                self._random_delay(delay_base, delay_base + 2)
                
                # Check for temporary server errors
                title = (self.driver.title or "").lower()
                source = (self.driver.page_source or "").lower()
                
                is_error = False
                if "502 bad gateway" in title or "502 bad gateway" in source:
                    is_error = True
                    logger.warning("502 Bad Gateway detected!")
                elif "503 service" in title or "503 service" in source:
                    is_error = True
                    logger.warning("503 Service Unavailable detected!")
                elif "504 gateway" in title or "504 gateway" in source:
                    is_error = True
                    logger.warning("504 Gateway Timeout detected!")
                elif "error 52" in title or "error 52" in source:
                    is_error = True
                    logger.warning("Cloudflare 5xx Error detected!")
                
                if not is_error:
                    return True
                
            except Exception as e:
                logger.warning(f"Error loading page {url} on attempt {attempt + 1}: {e}")
            
            sleep_time = delay_base * (2 ** attempt) + random.uniform(0.5, 1.5)
            logger.info(f"Retrying page load in {sleep_time:.1f}s...")
            time.sleep(sleep_time)
            
        return False

    def _random_delay(self, min_s: float = 1.0, max_s: float = 3.0):
        """Human-like random delay"""
        time.sleep(random.uniform(min_s, max_s))

    def _solve_qaptcha(self) -> bool:
        """
        Solve the QapTcha jQuery UI slider with up to 2 retries.
        Uses JavaScript MouseEvent (works in headless=new on Termux ARM64).
        """
        for attempt in range(2):
            try:
                if attempt > 0:
                    logger.info(f"Retrying QapTcha solution (attempt {attempt + 1}/2)...")
                    try:
                        self.driver.execute_script("location.reload(true);")
                    except Exception:
                        self.driver.refresh()
                    self._random_delay(3, 5)

                # Wait for slider to be present
                wait = WebDriverWait(self.driver, 15)
                slider = wait.until(
                    EC.presence_of_element_located((By.CSS_SELECTOR, ".Slider"))
                )
                logger.info("QapTcha slider found, solving...")

                # Get slider dimensions
                try:
                    bg_slider = self.driver.find_element(By.CSS_SELECTOR, ".bgSlider")
                    bg_width = bg_slider.size["width"]
                    slider_width = slider.size["width"]
                except Exception:
                    bg_width = 300
                    slider_width = 50
                distance = bg_width - slider_width + 10

                # Use JavaScript MouseEvent from first attempt (more reliable in headless)
                logger.info("Solving QapTcha slider via JavaScript MouseEvent...")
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

                # Wait for QapTcha to unlock (hidden field gets populated with token)
                solved = False
                start_time = time.time()
                _poll_iter = 0
                while time.time() - start_time < 10.0:
                    _poll_iter += 1
                    # 1.2 — poll cancellation every ~5s (every 10 iterations of 0.5s sleep)
                    if _poll_iter % 10 == 0 and getattr(self, "_is_cancelled", None) and self._is_cancelled():
                        logger.info("QapTcha polling cancelled by user")
                        return False
                    try:
                        hidden = self.driver.find_element(By.CSS_SELECTOR,
                            ".QapTcha input[type='hidden']")
                        val = hidden.get_attribute("value")
                        if val and len(val) > 0:
                            solved = True
                            break
                    except Exception:
                        pass
                    time.sleep(0.5)

                if solved:
                    logger.info("✅ QapTcha slider solved!")
                    self._random_delay(0.5, 1.5)
                    return True

                logger.warning(f"QapTcha slider did not activate on attempt {attempt + 1}")
            except TimeoutException:
                logger.error(f"QapTcha slider not found on page (attempt {attempt + 1}/2)")
            except Exception as e:
                logger.error(f"QapTcha error (attempt {attempt + 1}/2): {e}")

        logger.error("❌ QapTcha slider failed all attempts")
        return False

    def _solve_turnstile(self) -> bool:
        """
        Click Cloudflare Turnstile checkbox if present and verify the token.
        Returns True if solved/not needed, False if present but unsolved.
        """
        try:
            # 1. Check if Turnstile is already solved
            try:
                token = self.driver.execute_script(
                    "return (document.getElementsByName('cf-turnstile-response')[0] || {}).value || "
                    "(document.getElementsByName('g-recaptcha-response')[0] || {}).value || '';"
                )
                if token:
                    logger.info("✅ Turnstile already solved (token present)")
                    return True
            except Exception as e:
                logger.debug(f"Error pre-checking Turnstile token: {e}")

            # 2. Check if Turnstile iframe or container is present
            iframes = self.driver.find_elements(
                By.CSS_SELECTOR,
                "iframe[src*='challenges.cloudflare.com'], "
                "iframe[src*='turnstile'], "
                "iframe[id^='cf-chl-widget-']"
            )

            turnstile_container = None
            try:
                turnstile_container = self.driver.find_element(
                    By.CSS_SELECTOR, ".cf-turnstile, [data-sitekey]"
                )
            except Exception:
                pass

            if not iframes and not turnstile_container:
                logger.info("No Turnstile widget found on page — continuing")
                return True
            
            # Container exists but iframe not rendered (headless block / not needed) — skip
            if not iframes and turnstile_container:
                logger.info("Turnstile container present but widget not rendered (no iframe) — skipping")
                return True

            # 3. If Turnstile is present, click it
            clicked = False
            if iframes:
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
                        logger.info("✅ Turnstile checkbox clicked in iframe")
                        clicked = True
                        break
                    except Exception as fe:
                        logger.debug(f"Failed clicking Turnstile inside iframe: {fe}")
                        self.driver.switch_to.default_content()
            
            if not clicked and turnstile_container:
                try:
                    self.driver.execute_script(
                        "arguments[0].scrollIntoView({block: 'center'});", turnstile_container
                    )
                    self._random_delay(0.5, 1.0)
                    inner_iframes = turnstile_container.find_elements(By.TAG_NAME, "iframe")
                    if inner_iframes:
                        self.driver.switch_to.frame(inner_iframes[0])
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
                        logger.info("✅ Turnstile clicked via inner iframe")
                        clicked = True
                except Exception as ce:
                    logger.debug(f"Failed clicking Turnstile container: {ce}")
                    self.driver.switch_to.default_content()

            # 4. Poll for the solved token
            logger.info("Waiting for Turnstile response token...")
            for attempt in range(15):
                try:
                    token = self.driver.execute_script(
                        "return (document.getElementsByName('cf-turnstile-response')[0] || {}).value || "
                        "(document.getElementsByName('g-recaptcha-response')[0] || {}).value || '';"
                    )
                    if token:
                        logger.info("✅ Turnstile verified solved (token found)")
                        self._random_delay(1.0, 2.0)
                        return True
                except Exception as te:
                    logger.debug(f"Error checking Turnstile token: {te}")
                self._random_delay(1.0, 1.0)

            logger.warning("❌ Turnstile verification failed: token not found after waiting")
            return False

        except Exception as e:
            logger.warning(f"Turnstile handling error: {e}")
            return False

    def login(self, email: str, password: str, clear_cookies: bool = False) -> bool:
        """Log in to all.mmotop.ru"""
        self.last_login_error = ""
        try:
            logger.info(f"Logging in: {email}")
            if not self._safe_get(self.login_url, max_retries=3, delay_base=2):
                self.last_login_error = "Не удалось загрузить страницу входа (отменено или ошибка сети)"
                logger.error(self.last_login_error)
                return False

            # Check for Cloudflare direct block
            if "Just a moment..." in self.driver.title or "Cloudflare" in self.driver.title:
                self.last_login_error = "Заблокировано Cloudflare (страница входа не загрузилась)"
                logger.error(self.last_login_error)
                return False

            # If requested, clear cookies and reload page to avoid session issues
            if clear_cookies:
                try:
                    self.driver.delete_all_cookies()
                    logger.info("Cleared cookies on retry request")
                    if not self._safe_get(self.login_url, max_retries=2, delay_base=1):
                        self.last_login_error = "Не удалось загрузить страницу входа после очистки cookies"
                        logger.error(self.last_login_error)
                        return False
                except Exception as ce:
                    logger.warning(f"Failed to clear cookies: {ce}")

            # Check if already logged in (redirected away from sign_in)
            if "sign_in" not in self.driver.current_url:
                logger.info(f"Already logged in as {email} (redirected to {self.driver.current_url})")
                return True

            # Wait for email field
            try:
                email_field = WebDriverWait(self.driver, 15).until(
                    EC.presence_of_element_located((By.ID, "user_email"))
                )
            except TimeoutException:
                # Re-check if redirected in case of slower load/redirect
                if "sign_in" not in self.driver.current_url:
                    logger.info(f"Already logged in as {email} (late check, redirected to {self.driver.current_url})")
                    return True
                self.last_login_error = "Таймаут: поле email не найдено (страница не загрузилась/заблокирована)"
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

            # Solve Turnstile if present on login page
            self._random_delay(1, 2)
            try:
                self._solve_turnstile()
            except Exception as te:
                logger.warning(f"Turnstile error on login (non-critical): {te}")

            # Click login button (sign_in)
            self._random_delay(0.5, 1.5)
            try:
                login_btn = self.driver.find_element(By.CSS_SELECTOR, "input[name='sign_in']")
                self.driver.execute_script("arguments[0].click();", login_btn)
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
                    logger.debug(f"Could not extract login error text: {ee}")
                
                self.last_login_error = error_msg
                logger.error(self.last_login_error)
                return False

            logger.info(f"✅ Login successful: {email}")
            self._random_delay(1, 2)
            return True

        except Exception as e:
            error_class = e.__class__.__name__
            self.last_login_error = f"Ошибка входа ({error_class}): {str(e)[:120]}"
            logger.error(f"Login error for {email}: {e}")
            return False

    def vote(self, nickname: str, take_screenshot: bool = False, is_final_attempt: bool = False) -> dict:
        """
        Perform the voting process for a logged-in account.
        Returns: {"success": bool, "screenshot": path, "error": str}
        """
        result = {"success": False, "screenshot": "", "error": ""}

        try:
            # Navigate to vote page
            logger.info(f"Navigating to vote page: {self.server_url}")
            if not self._safe_get(self.server_url, max_retries=3, delay_base=3):
                result["error"] = "Не удалось загрузить страницу голосования (отменено или ошибка сети)"
                logger.error(result["error"])
                return result

            # Check if redirected to profile (means account is not activated)
            if "/profile" in self.driver.current_url:
                logger.warning(f"⚠️ Account is not activated (redirected to profile): {self.driver.current_url}")
                result["error"] = "account_not_activated"
                return result

            # Check if we have already voted today
            page_text_lower = self.driver.page_source.lower()
            already_voted = False

            # 1. Search inside alert/flash containers to avoid static rules false positives
            alert_elements = self.driver.find_elements(By.CSS_SELECTOR, ".alert, .notice, .flash, .alert-danger, .alert-success, .alert-warning, .error")
            for el in alert_elements:
                try:
                    el_text = el.text.lower()
                    if "вы уже голосовали сегодня" in el_text or "вы сможете проголосовать через" in el_text:
                        already_voted = True
                        break
                except Exception:
                    continue

            # 2. As a fallback, search the page text but make sure it's not the static rules paragraph
            if not already_voted:
                if "вы сможете проголосовать через" in page_text_lower:
                    already_voted = True
                elif "вы уже голосовали сегодня" in page_text_lower and "если вы уже голосовали сегодня" not in page_text_lower:
                    already_voted = True

            if already_voted:
                logger.info("ℹ️ Account has already voted today (timer/limitation found on page)")
                result["success"] = True
                result["already_voted"] = True
                if take_screenshot:
                    try:
                        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
                        nick_clean = nickname.replace(" ", "_")[:20]
                        filename = f"already_voted_{nick_clean}_{ts}.png"
                        filepath = os.path.join(SCREENSHOTS_DIR, filename)
                        os.makedirs(SCREENSHOTS_DIR, exist_ok=True)
                        self.driver.save_screenshot(filepath)
                        result["screenshot"] = filepath
                    except Exception as sse:
                        logger.warning(f"Failed to take already_voted screenshot: {sse}")
                return result

            # Step 1: Solve QapTcha slider
            if not self._solve_qaptcha():
                result["error"] = "QapTcha slider failed"
                logger.error(result["error"])
                return result

            self._random_delay(1, 2)

            # Step 2: Fill nickname
            try:
                input_field = None
                
                # Try multiple selectors to find the input field
                selectors = [
                    (By.CSS_SELECTOR, "#charname input"),
                    (By.CSS_SELECTOR, "input#charname"),
                    (By.CSS_SELECTOR, "input[name*='charname']"),
                    (By.CSS_SELECTOR, "input[name^='vote[']"),
                    (By.ID, "charname")
                ]
                
                for by, sel in selectors:
                    try:
                        element = WebDriverWait(self.driver, 5).until(
                            EC.presence_of_element_located((by, sel))
                        )
                        if element.tag_name == "input":
                            input_field = element
                            break
                        else:
                            try:
                                input_field = element.find_element(By.TAG_NAME, "input")
                                break
                            except Exception:
                                pass
                    except Exception:
                        continue
                        
                if not input_field:
                    raise Exception("Nickname input field not found using any selectors")
                
                # Scroll element to center of viewport
                self.driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", input_field)
                self._random_delay(0.5, 1)
                
                # Try to wait until it's clickable
                try:
                    WebDriverWait(self.driver, 5).until(EC.element_to_be_clickable(input_field))
                except Exception:
                    logger.warning("Input field not clickable according to EC, will try forcing interaction")
                
                # Clear and send keys
                try:
                    input_field.clear()
                    self._random_delay(0.2, 0.5)
                    input_field.send_keys(nickname)
                    logger.info(f"✅ Nickname entered via send_keys: {nickname}")
                except Exception as ske:
                    logger.warning(f"Failed to enter nickname via send_keys ({ske}), trying JavaScript fallback")
                    # JavaScript fallback that triggers input and change events
                    self.driver.execute_script("""
                        var el = arguments[0];
                        var val = arguments[1];
                        el.value = val;
                        el.dispatchEvent(new Event('input', { bubbles: true }));
                        el.dispatchEvent(new Event('change', { bubbles: true }));
                    """, input_field, nickname)
                    logger.info(f"✅ Nickname entered via JavaScript fallback: {nickname}")
                    
                self._random_delay(0.5, 1.5)
            except Exception as e:
                result["error"] = f"Could not fill nickname: {e}"
                logger.error(result["error"])
                return result

            # Step 3: Solve Turnstile if present
            self._random_delay(1, 2)
            if not self._solve_turnstile():
                result["error"] = "Turnstile handling failed"
                logger.error(result["error"])
                return result

            # Step 4: Click vote button
            self._random_delay(1, 2)
            try:
                vote_btn = None
                
                # List of possible selectors for the submit button
                button_selectors = [
                    (By.CSS_SELECTOR, "#check_vote_form input[type='submit']"),
                    (By.CSS_SELECTOR, "#check_vote_form button[type='submit']"),
                    (By.CSS_SELECTOR, "#check_vote_form input[value='ПРОГОЛОСОВАТЬ']"),
                    (By.CSS_SELECTOR, "#check_vote_form input[value*='ГОЛОС']"),
                    (By.CSS_SELECTOR, "#check_vote_form button[class*='vote']"),
                    (By.ID, "check_vote_form")  # Fallback to the form itself
                ]
                
                for by, sel in button_selectors:
                    try:
                        element = WebDriverWait(self.driver, 5).until(
                            EC.presence_of_element_located((by, sel))
                        )
                        if element.is_displayed():
                            vote_btn = element
                            break
                    except Exception:
                        continue
                        
                if not vote_btn:
                    raise Exception("Vote button not found using any selectors")
                
                # Scroll button into view
                self.driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", vote_btn)
                self._random_delay(0.5, 1)
                
                # Check tag name before clicking, as clicking might navigate/refresh and make the element stale
                is_form = False
                try:
                    is_form = (vote_btn.tag_name == "form")
                except Exception as te:
                    logger.debug(f"Could not get tag name: {te}")
                
                # Click it via JavaScript to bypass overlay/interactivity issues
                # IMPORTANT: vote_btn has disabled attribute. Rails UJS skips disabled buttons.
                # Instead, find and submit the actual form directly.
                try:
                    self.driver.execute_script("""
                        // Enable the button first, then try clicking
                        var btn = arguments[0];
                        btn.disabled = false;
                        btn.click();
                    """, vote_btn)
                    logger.info("✅ Vote button enabled and clicked via JavaScript!")
                except Exception as ce:
                    logger.warning(f"Button click failed, trying form submit: {ce}")
                    # Fallback: submit the form directly
                    self.driver.execute_script("document.getElementById('new_vote').submit();")
                    logger.info("✅ Form submitted via direct submit()!")
                
                # Also try standard submit if we resolved to the form element
                if is_form:
                    try:
                        self.driver.execute_script("arguments[0].submit();", vote_btn)
                        logger.info("✅ Form submitted via submit() fallback!")
                    except Exception as se:
                        logger.debug(f"Form submission fallback error: {se}")
                        
            except Exception as e:
                result["error"] = f"Could not click vote button: {e}"
                logger.error(result["error"])
                return result

            # Wait for vote to register (polling for success or redirect)
            confirmed = False
            redirected = False
            redirect_time = 0
            
            for _ in range(50):  # Wait up to 15 seconds
                current_url = self.driver.current_url.lower()
                page_text = self.driver.page_source.lower()
                
                # Check if we redirected to the votes page
                if "/users/votes" in current_url:
                    redirected = True
                    # Check if success banner has rendered in page source
                    if "важная информация" in page_text or "голос принят" in page_text or "информация о ваших голосах" in page_text:
                        logger.info("✅ Redirected to votes history and success message found!")
                        confirmed = True
                        break
                    else:
                        # Wait up to 3 seconds for content to load on the votes page
                        redirect_time += 0.3
                        if redirect_time > 3.0:
                            logger.info("✅ Redirected to /users/votes but banner text not found, continuing anyway")
                            confirmed = True
                            break
                        logger.info("Redirected to /users/votes, waiting for content to render...")
                
                # Check flash alerts on the current page (e.g. if we got blocked or success shows as flash on same page)
                alert_elements = self.driver.find_elements(By.CSS_SELECTOR, ".alert, .notice, .flash, .alert-danger, .alert-success, .alert-warning, .error")
                for el in alert_elements:
                    try:
                        el_text = el.text.lower()
                        if any(kw in el_text for kw in ["голос принят", "важная информация", "информация о ваших голосах"]):
                            logger.info(f"✅ Success flash banner detected: {el_text[:60]}")
                            confirmed = True
                            break
                        if any(kw in el_text for kw in ["вы уже голосовали сегодня", "вы сможете проголосовать через"]):
                            logger.info(f"ℹ️ Already voted flash banner detected: {el_text[:60]}")
                            confirmed = True
                            result["already_voted"] = True
                            break
                    except Exception:
                        continue
                
                # Check for visible countdown timer elements showing we already voted
                if not confirmed:
                    timer_elements = self.driver.find_elements(By.CSS_SELECTOR, ".vote-timer, [class*='timer'], [class*='countdown']")
                    for el in timer_elements:
                        try:
                            if el.is_displayed():
                                el_text = el.text.lower()
                                if any(kw in el_text for kw in ["час", "мин", "сек", "до следующего"]) or ":" in el_text or any(char.isdigit() for char in el_text):
                                    logger.info(f"ℹ️ Visible timer countdown detected: {el_text[:60]}")
                                    confirmed = True
                                    result["already_voted"] = True
                                    break
                        except Exception:
                            continue

                if confirmed:
                    break
                time.sleep(0.3)

            # Ensure screenshot is taken for either success or failure
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            nick_clean = nickname.replace(" ", "_")[:20]
            
            if not confirmed:
                result["error"] = "Не удалось подтвердить голос: на странице не появилось сообщение 'Важная информация'"
                logger.error(result["error"])
                if take_screenshot and is_final_attempt:
                    try:
                        filename = f"fail_final_{nick_clean}_{ts}.png"
                        filepath = os.path.join(SCREENSHOTS_DIR, filename)
                        os.makedirs(SCREENSHOTS_DIR, exist_ok=True)
                        self.driver.save_screenshot(filepath)
                        logger.info(f"❌ Final failed vote screenshot saved: {filepath}")
                        result["screenshot"] = filepath
                    except Exception as sse:
                        logger.warning(f"Failed to take final fail screenshot: {sse}")
                return result

            try:
                filename = f"success_{nick_clean}_{ts}.png"
                filepath = os.path.join(SCREENSHOTS_DIR, filename)
                os.makedirs(SCREENSHOTS_DIR, exist_ok=True)
                self.driver.save_screenshot(filepath)
                logger.info(f"✅ Success screenshot saved: {filepath}")
                result["screenshot"] = filepath
            except Exception as sse:
                logger.warning(f"Failed to take success screenshot: {sse}")

            result["success"] = True
            return result

        except Exception as e:
            result["error"] = f"Vote process error: {str(e)[:200]}"
            logger.error(result["error"])
            return result

    def logout(self):
        """Log out from the site"""
        try:
            self._safe_get(f"{config.MMOTOP_URL}/users/sign_out", max_retries=2, delay_base=2)
            logger.info("✅ Logged out")
        except Exception as e:
            logger.warning(f"Logout error (non-critical): {e}")

    def close(self):
        """Close the browser"""
        if self.driver:
            try:
                self.driver.quit()
            except:
                pass
            self.driver = None
            
        if self._ext_dir and os.path.exists(self._ext_dir):
            try:
                import shutil
                shutil.rmtree(self._ext_dir)
                logger.info(f"Cleaned up temporary proxy extension directory: {self._ext_dir}")
            except Exception as e:
                logger.warning(f"Failed to clean up proxy extension directory {self._ext_dir}: {e}")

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
        max_attempts = 3 if config.USE_PROXY else 1
        if server_id:
            self.set_server_id(server_id)
        current_proxy = proxy
        tried_proxies = set()
        
        result = {"success": False, "screenshot": "", "error": ""}

        # Stash cancel-checker on the instance so internal helpers (_safe_get,
        # _solve_qaptcha, etc.) can poll it without changing their signatures.
        self._is_cancelled = is_cancelled

        from utils.proxy import resolve_and_verify_proxy
        from db.models import update_proxy_status

        for attempt in range(max_attempts):
            if is_cancelled and is_cancelled():
                logger.info("Voting cancelled by user, aborting retries")
                result["error"] = "Отменено пользователем"
                return result

            resolved_proxy = ""
            if config.USE_PROXY:
                # Determine proxy to check
                if current_proxy and current_proxy not in tried_proxies:
                    resolved_proxy = resolve_and_verify_proxy(current_proxy, force_proxy_check)
                    tried_proxies.add(current_proxy)
                    if not resolved_proxy:
                        # Fallback to any working proxy if assigned fails
                        resolved_proxy = resolve_and_verify_proxy("", force_check=True)
                else:
                    resolved_proxy = resolve_and_verify_proxy("", force_check=True)

                # Ensure we don't try same proxy again
                if resolved_proxy and resolved_proxy in tried_proxies:
                    for _ in range(5):
                        resolved_proxy = resolve_and_verify_proxy("", force_check=True)
                        if not resolved_proxy or resolved_proxy not in tried_proxies:
                            break

                if resolved_proxy:
                    tried_proxies.add(resolved_proxy)
                else:
                    # No more working proxies available in database
                    if attempt == 0:
                        result["error"] = "нет доступных рабочих прокси"
                        logger.error(result["error"])
                        return result
                    else:
                        break
            else:
                resolved_proxy = ""

            logger.info(f"Using proxy (attempt {attempt + 1}/{max_attempts}): {resolved_proxy[:40] if resolved_proxy else 'direct'}")

            try:
                if is_cancelled and is_cancelled():
                    logger.info("Voting cancelled by user, aborting before browser creation")
                    result["error"] = "Отменено пользователем"
                    return result

                logger.info(f"=== Starting vote attempt {attempt + 1} for {email} ===")

                # Create browser WITH verified proxy and profile
                self._create_driver(proxy=resolved_proxy or "", email=email)

                if resolved_proxy:
                    try:
                        from db.models import update_proxy_last_used
                        update_proxy_last_used(resolved_proxy)
                    except Exception as e:
                        logger.warning(f"Failed to update proxy last_used: {e}")

                # Login (clear cookies if this is a retry attempt)
                if not self.login(email, password, clear_cookies=(attempt > 0)):
                    login_err = self.last_login_error or "Login failed"
                    self.close()

                    # Check for explicit wrong credentials or ban messages
                    lower_err = login_err.lower()
                    is_cred_error = (
                        "неверн" in lower_err 
                        or "неправиль" in lower_err 
                        or "забанен" in lower_err 
                        or "banned" in lower_err
                        or "аккаунт заблокирован" in lower_err
                        or "пользователь заблокирован" in lower_err
                    )

                    if is_cred_error:
                        result["error"] = login_err
                        logger.error(f"Credentials/Account error, aborting retries: {login_err}")
                        return result

                    # Otherwise mark proxy as failed in database only for proxy/network-like failures.
                    if resolved_proxy and self._should_mark_proxy_failed(login_err):
                        try:
                            from db.models import get_db, update_proxy_status
                            conn = get_db()
                            row = conn.execute("SELECT id FROM proxies WHERE proxy=?", (resolved_proxy,)).fetchone()
                            if row:
                                update_proxy_status(row["id"], "failed")
                                logger.info(f"Marked non-working proxy as failed: {resolved_proxy[:40]}")
                        except Exception as db_err:
                            logger.warning(f"Failed to mark proxy as failed: {db_err}")

                    logger.warning(f"Attempt {attempt + 1} failed: {login_err}. Retrying...")
                    result["error"] = login_err
                    continue

                # Vote (no screenshot by default)
                if is_cancelled and is_cancelled():
                    logger.info("Voting cancelled by user, aborting before vote")
                    self.close()
                    result["error"] = "Отменено пользователем"
                    return result

                vote_res = self.vote(nickname, take_screenshot=take_screenshot, is_final_attempt=(attempt == max_attempts - 1))
                if not vote_res["success"]:
                    vote_err = vote_res.get("error", "Vote failed")
                    if not config.USE_PERSISTENT_PROFILES:
                        self.logout()
                    self.close()

                    # Mark proxy as failed only for proxy/network-like failures.
                    if resolved_proxy and self._should_mark_proxy_failed(vote_err):
                        try:
                            from db.models import get_db, update_proxy_status
                            conn = get_db()
                            row = conn.execute("SELECT id FROM proxies WHERE proxy=?", (resolved_proxy,)).fetchone()
                            if row:
                                update_proxy_status(row["id"], "failed")
                                logger.info(f"Marked proxy as failed after vote fail: {resolved_proxy[:40]}")
                        except Exception as db_err:
                            logger.warning(f"Failed to mark proxy as failed: {db_err}")

                    if vote_err == "account_not_activated":
                        result["error"] = vote_err
                        logger.error("Account is not activated on MMOTOP, aborting retries")
                        return result

                    logger.warning(f"Attempt {attempt + 1} vote failed: {vote_err}. Retrying...")
                    result["error"] = vote_err
                    continue

                # Success!
                result = vote_res
                result["proxy"] = resolved_proxy
                if not config.USE_PERSISTENT_PROFILES:
                    self.logout()
                self.close()
                logger.info(f"=== Finished {email}: success=True ===")
                return result

            except Exception as e:
                run_err = f"Run error: {str(e)[:200]}"
                logger.error(run_err)
                self.close()

                # Mark proxy as failed in database after exception
                if resolved_proxy:
                    try:
                        from db.models import get_db, update_proxy_status
                        conn = get_db()
                        row = conn.execute("SELECT id FROM proxies WHERE proxy=?", (resolved_proxy,)).fetchone()
                        if row:
                            update_proxy_status(row["id"], "failed")
                            logger.info(f"Marked non-working proxy as failed after exception: {resolved_proxy[:40]}")
                    except Exception as db_err:
                        logger.warning(f"Failed to mark proxy as failed: {db_err}")

                result["error"] = run_err
                if attempt == max_attempts - 1:
                    return result

                logger.warning(f"Attempt {attempt + 1} threw exception. Retrying...")
                continue

        return result

    def run_all_active(self, is_cancelled = None) -> list[dict]:
        """
        Run voting for all active accounts sequentially.
        Each account gets its own proxy (auto-assigned) and browser session.
        """
        from db.models import get_active_accounts, save_vote_result

        accounts = get_active_accounts()
        if not accounts:
            logger.info("No active accounts to vote")
            return []

        results = []
        for account in accounts:
            if is_cancelled and is_cancelled():
                logger.info("Voting run cancelled by user/admin, aborting loop...")
                break

            # Add delay between accounts (human-like)
            delay = random.randint(config.VOTE_DELAY_MIN, config.VOTE_DELAY_MAX)
            logger.info(f"Waiting {delay}s before next account...")
            
            # Sleep in small chunks to support responsive cancellation
            sleep_elapsed = 0
            while sleep_elapsed < delay:
                if is_cancelled and is_cancelled():
                    break
                time.sleep(1)
                sleep_elapsed += 1
                
            if is_cancelled and is_cancelled():
                logger.info("Voting run cancelled by user/admin, aborting loop...")
                break

            # Run vote
            result = self.run_account(
                email=account["email"],
                password=account["password"],
                nickname=account.get("nickname", ""),
                proxy=account.get("proxy", ""),
                server_id=account.get("server_id", ""),
                is_cancelled=is_cancelled,
            )

            save_vote_result(account, result, server_id=account.get("server_id", ""))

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
