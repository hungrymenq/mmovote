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

from seleniumbase import Driver
from seleniumbase.undetected import Chrome as UndetectedChrome
from selenium.webdriver.common.by import By
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import TimeoutException, NoSuchElementException

import config
from db.models import add_vote, update_account_after_vote, add_log

logger = logging.getLogger("mmovote.engine")

# Monkeypatch SeleniumBase proxy extension creation to use fixed MV3 asyncBlocking code
import zipfile
from contextlib import suppress
import seleniumbase.core.proxy_helper as sb_proxy_helper

def fixed_create_proxy_ext(
    proxy_string,
    proxy_user,
    proxy_pass,
    proxy_scheme="http",
    bypass_list=None,
    zip_it=True,
):
    if not bypass_list:
        bypass_list = ""
        
    proxy_protocol = ""
    if proxy_string.count("://") == 1:
        proxy_protocol = proxy_string.split("://")[0] + "://"
        proxy_string = proxy_string.split("://")[1]
    proxy_host = proxy_protocol + proxy_string.split(":")[0]
    proxy_port = proxy_string.split(":")[1]
    
    background_js = (
        "var config = {\n"
        "    mode: 'fixed_servers',\n"
        "    rules: {\n"
        "      singleProxy: {\n"
        "        scheme: 'http',\n"
        "        host: '%s',\n"
        "        port: parseInt('%s')\n"
        "      },\n"
        "    bypassList: ['%s']\n"
        "    }\n"
        "  };\n"
        "chrome.proxy.settings.set({value: config, scope: 'regular'}, function() {});\n"
        "chrome.webRequest.onAuthRequired.addListener(\n"
        "    (details, callback) => {\n"
        "        callback({\n"
        "            authCredentials: {\n"
        "                username: '%s',\n"
        "                password: '%s'\n"
        "            }\n"
        "        });\n"
        "    },\n"
        "    {urls: ['<all_urls>']},\n"
        "    ['asyncBlocking']\n"
        ");" % (
            proxy_scheme,
            proxy_host,
            proxy_port,
            bypass_list,
            proxy_user,
            proxy_pass,
        )
    )
    
    manifest_json = (
        "{\n"
        "\"version\": \"1.0.0\",\n"
        "\"manifest_version\": 3,\n"
        "\"name\": \"Chrome Proxy\",\n"
        "\"permissions\": [\n"
        "    \"proxy\",\n"
        "    \"tabs\",\n"
        "    \"unlimitedStorage\",\n"
        "    \"storage\",\n"
        "    \"webRequest\",\n"
        "    \"webRequestAuthProvider\"\n"
        "],\n"
        "\"host_permissions\": [\n"
        "    \"<all_urls>\"\n"
        "],\n"
        "\"background\": {\n"
        "\"service_worker\": \"background.js\"\n"
        "},\n"
        "\"minimum_chrome_version\":\"88.0.0\"\n"
        "}"
    )
    
    downloads_path = os.path.join(os.path.abspath("."), sb_proxy_helper.DOWNLOADS_DIR)
    if not os.path.exists(downloads_path):
        os.mkdir(downloads_path)
        
    if zip_it:
        zf = zipfile.ZipFile(sb_proxy_helper.PROXY_ZIP_PATH, mode="w")
        zf.writestr("background.js", background_js)
        zf.writestr("manifest.json", manifest_json)
        zf.close()
        with suppress(Exception):
            import seleniumbase.fixtures.shared_utils as shared_utils
            shared_utils.make_writable(sb_proxy_helper.PROXY_ZIP_PATH)
    else:
        proxy_ext_dir = sb_proxy_helper.PROXY_DIR_PATH
        if not os.path.exists(proxy_ext_dir):
            os.mkdir(proxy_ext_dir)
        with suppress(Exception):
            import seleniumbase.fixtures.shared_utils as shared_utils
            shared_utils.make_writable(proxy_ext_dir)
        manifest_file = os.path.join(proxy_ext_dir, "manifest.json")
        with open(manifest_file, mode="w") as f:
            f.write(manifest_json)
        background_file = os.path.join(proxy_ext_dir, "background.js")
        with open(background_file, mode="w") as f:
            f.write(background_js)

sb_proxy_helper.create_proxy_ext = fixed_create_proxy_ext

SCREENSHOTS_DIR = "screenshots"


class VoteEngine:
    """Manages the voting process for one account at a time"""

    def __init__(self):
        self.driver: Optional[Driver] = None
        self.server_url = f"{config.MMOTOP_URL}/servers/{config.SERVER_ID}/votes/new"
        self.login_url = f"{config.MMOTOP_URL}/users/sign_in"
        self.last_login_error = ""

    def _create_driver(self, proxy: str = "") -> Driver:
        """Create a stealth browser instance"""
        options = []
        if proxy:
            options.append(f"--proxy-server={proxy}")
        if config.CHROMIUM_PATH:
            options.append(f"--binary={config.CHROMIUM_PATH}")

        # Clean proxy string for SeleniumBase Driver call (remove http:// or https:// prefix to allow correct credentials parsing)
        sb_proxy = proxy
        if proxy.startswith("http://"):
            sb_proxy = proxy[7:]
        elif proxy.startswith("https://"):
            sb_proxy = proxy[8:]

        # Handle authenticated proxies via a custom MV3 extension to avoid browser prompts
        if "@" in sb_proxy:
            logger.info("Authenticated proxy detected. Generating custom extension and using non-UC mode...")
            try:
                username_password, host_port = sb_proxy.split("@", 1)
                proxy_user, proxy_pass = username_password.split(":", 1)
                proxy_host, proxy_port = host_port.split(":", 1)
                
                proxy_ext_dir = os.path.abspath(os.path.join("downloaded_files", "proxy_ext_dir"))
                if not os.path.exists(proxy_ext_dir):
                    os.makedirs(proxy_ext_dir)
                    
                background_js = (
                    "var config = {\n"
                    "    mode: 'fixed_servers',\n"
                    "    rules: {\n"
                    "      singleProxy: {\n"
                    "        scheme: 'http',\n"
                    "        host: '%s',\n"
                    "        port: parseInt('%s')\n"
                    "      }\n"
                    "    }\n"
                    "  };\n"
                    "chrome.proxy.settings.set({value: config, scope: 'regular'}, function() {});\n"
                    "chrome.webRequest.onAuthRequired.addListener(\n"
                    "    (details, callback) => {\n"
                    "        callback({\n"
                    "            authCredentials: {\n"
                    "                username: '%s',\n"
                    "                password: '%s'\n"
                    "            }\n"
                    "        });\n"
                    "    },\n"
                    "    {urls: ['<all_urls>']},\n"
                    "    ['asyncBlocking']\n"
                    ");" % (proxy_host, proxy_port, proxy_user, proxy_pass)
                )
                
                manifest_json = """{
"version": "1.0.0",
"manifest_version": 3,
"name": "Chrome Proxy",
"permissions": [
    "proxy",
    "tabs",
    "unlimitedStorage",
    "storage",
    "webRequest",
    "webRequestAuthProvider"
],
"host_permissions": [
    "<all_urls>"
],
"background": {
    "service_worker": "background.js"
},
"minimum_chrome_version":"88.0.0"
}"""
                with open(os.path.join(proxy_ext_dir, "manifest.json"), "w", encoding="utf-8") as f:
                    f.write(manifest_json)
                with open(os.path.join(proxy_ext_dir, "background.js"), "w", encoding="utf-8") as f:
                    f.write(background_js)
                
                driver = Driver(
                    browser="chrome",
                    uc=False,  # Force non-UC for extension settings to apply correctly
                    headless=config.HEADLESS,
                    incognito=False,
                    agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
                    locale_code="ru",
                    disable_csp=True,
                    enable_sync=False,
                    use_auto_ext=False,
                    no_sandbox=True,
                    disable_gpu=True,
                    extension_dir=proxy_ext_dir,
                )
                self.driver = driver
                driver.set_window_size(1280, 720)
                return driver
            except Exception as ex:
                logger.warning(f"Failed to launch authenticated proxy with custom extension: {ex}. Falling back to default...")
                self.close()

        try:
            logger.info("Attempting to launch browser with SeleniumBase uc=True...")
            driver = Driver(
                browser="chrome",
                uc=True,  # Undetected Chrome mode
                headless=config.HEADLESS,  # Must be visible for QapTcha + Turnstile
                incognito=False,
                agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
                locale_code="ru",
                # Disable automation flags
                disable_csp=True,
                enable_sync=False,
                use_auto_ext=False,
                no_sandbox=True,
                disable_gpu=True,
                **({} if not sb_proxy else {"proxy": sb_proxy}),
            )
            self.driver = driver
        except Exception as e:
            logger.warning(f"Failed to launch with SeleniumBase uc=True: {e}. Trying SeleniumBase uc=False...")
            try:
                driver = Driver(
                    browser="chrome",
                    uc=False,  # Fall back to standard SeleniumBase
                    headless=config.HEADLESS,
                    incognito=False,
                    agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
                    locale_code="ru",
                    # Disable automation flags
                    disable_csp=True,
                    enable_sync=False,
                    use_auto_ext=False,
                    no_sandbox=True,
                    disable_gpu=True,
                    **({} if not sb_proxy else {"proxy": sb_proxy}),
                )
                self.driver = driver
            except Exception as e2:
                logger.warning(f"Failed to launch with SeleniumBase uc=False: {e2}. Falling back to standard selenium.webdriver.Chrome...")
                from selenium import webdriver
                from selenium.webdriver.chrome.options import Options
                from selenium.webdriver.chrome.service import Service

                termux_chrome = "/data/data/com.termux/files/usr/bin/chromium"
                termux_chrome_alt = "/data/data/com.termux/files/usr/bin/chromium-browser"
                termux_driver = "/data/data/com.termux/files/usr/bin/chromedriver"
                
                if not os.path.exists(termux_chrome) and os.path.exists(termux_chrome_alt):
                    termux_chrome = termux_chrome_alt

                chrome_options = Options()
                if config.HEADLESS:
                    chrome_options.add_argument("--headless")
                chrome_options.add_argument("--no-sandbox")
                chrome_options.add_argument("--disable-gpu")
                chrome_options.add_argument("--disable-dev-shm-usage")
                chrome_options.add_argument("--user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36")
                
                # Stealth arguments to bypass Cloudflare Turnstile detection in standard Selenium
                chrome_options.add_argument("--disable-blink-features=AutomationControlled")
                chrome_options.add_experimental_option("excludeSwitches", ["enable-automation"])
                chrome_options.add_experimental_option('useAutomationExtension', False)
                
                if proxy:
                    chrome_options.add_argument(f"--proxy-server={proxy}")

                # Configure Termux specific paths if they exist
                if os.path.exists(termux_chrome):
                    logger.info(f"Termux detected. Using system chromium: {termux_chrome}")
                    chrome_options.binary_location = termux_chrome
                elif config.CHROMIUM_PATH:
                    chrome_options.binary_location = config.CHROMIUM_PATH

                if os.path.exists(termux_driver):
                    logger.info(f"Termux detected. Using system chromedriver: {termux_driver}")
                    service = Service(executable_path=termux_driver)
                else:
                    service = Service()

                driver = webdriver.Chrome(service=service, options=chrome_options)
                self.driver = driver
                
                # Execute CDP command to disable navigator.webdriver property
                try:
                    driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {
                        "source": "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
                    })
                except Exception as cdpe:
                    logger.warning(f"Failed to execute stealth CDP command: {cdpe}")

        try:
            self.driver.set_window_size(1280, 720)
            return self.driver
        except Exception as se:
            logger.error(f"Failed to set window size: {se}")
            self.close()
            raise se

    def _safe_get(self, url, max_retries=3, delay_base=2):
        """Navigate to a URL with retries on network/502/503/504/Cloudflare block errors"""
        for attempt in range(max_retries):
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
            
        try:
            self.driver.get(url)
        except:
            pass
        return False

    def _random_delay(self, min_s: float = 1.0, max_s: float = 3.0):
        """Human-like random delay"""
        time.sleep(random.uniform(min_s, max_s))

    def _solve_qaptcha(self) -> bool:
        """
        Solve the QapTcha jQuery UI slider with up to 3 retries.
        QapTcha is a simple jQuery slider — just drag it to the right.
        """
        for attempt in range(3):
            try:
                if attempt > 0:
                    logger.info(f"Retrying QapTcha solution (attempt {attempt + 1}/3)...")
                    try:
                        self.driver.execute_script("location.reload(true);")
                    except:
                        self.driver.refresh()
                    self._random_delay(3, 5)

                # Wait for slider to be present
                wait = WebDriverWait(self.driver, 15)
                slider = wait.until(
                    EC.presence_of_element_located((By.CSS_SELECTOR, ".Slider"))
                )
                logger.info("QapTcha slider found, solving...")

                # Get slider dimensions
                slider_width = slider.size["width"]
                slider_x = slider.location["x"]

                # Get the bgSlider container width
                bg_slider = self.driver.find_element(By.CSS_SELECTOR, ".bgSlider")
                bg_width = bg_slider.size["width"]

                # Calculate distance to slide
                if bg_width == 0 or slider_width == 0:
                    bg_width = 300
                    slider_width = 50
                distance = bg_width - slider_width + 10  # Ensure we drag all the way to the end (overdrag is clamped by the widget)

                # Perform drag with human-like motion in a single continuous action chain
                if attempt == 0:
                    logger.info("Solving QapTcha slider via Selenium ActionChains...")
                    actions = ActionChains(self.driver)
                    actions.click_and_hold(slider)

                    # Move in steps (human-like)
                    steps = random.randint(6, 12)
                    step_size = distance / steps
                    for i in range(steps):
                        offset = step_size + random.uniform(-2, 2)
                        actions.move_by_offset(offset, random.uniform(-1, 1))

                    # Release the mouse at the end
                    actions.release()
                    actions.perform()
                else:
                    logger.info("Solving QapTcha slider via JavaScript fallback (simulated mouse events)...")
                    self.driver.execute_script("""
                        var slider = arguments[0];
                        var distance = arguments[1];
                        var rect = slider.getBoundingClientRect();
                        var startX = rect.left + rect.width / 2;
                        var startY = rect.top + rect.height / 2;
                        
                        var mousedown = new MouseEvent('mousedown', {
                            bubbles: true,
                            cancelable: true,
                            view: window,
                            clientX: startX,
                            clientY: startY,
                            button: 0,
                            buttons: 1
                        });
                        Object.defineProperty(mousedown, 'which', { get: function() { return 1; } });
                        slider.dispatchEvent(mousedown);
                        
                        var steps = 15;
                        var currentX = startX;
                        for (var i = 1; i <= steps; i++) {
                            currentX = startX + (distance * (i / steps));
                            var mousemove = new MouseEvent('mousemove', {
                                bubbles: true,
                                cancelable: true,
                                view: window,
                                clientX: currentX,
                                clientY: startY,
                                button: 0,
                                buttons: 1
                            });
                            Object.defineProperty(mousemove, 'which', { get: function() { return 1; } });
                            document.dispatchEvent(mousemove);
                        }
                        
                        var mouseup = new MouseEvent('mouseup', {
                            bubbles: true,
                            cancelable: true,
                            view: window,
                            clientX: currentX,
                            clientY: startY,
                            button: 0,
                            buttons: 1
                        });
                        Object.defineProperty(mouseup, 'which', { get: function() { return 1; } });
                        document.dispatchEvent(mouseup);
                    """, slider, distance)

                # Wait for QapTcha to unlock (hidden field gets populated with token)
                solved = False
                start_time = time.time()
                while time.time() - start_time < 10.0:
                    try:
                        hidden = self.driver.find_element(By.CSS_SELECTOR,
                            ".QapTcha input[type='hidden']")
                        val = hidden.get_attribute("value")
                        if val and len(val) > 0:
                            solved = True
                            break
                    except:
                        pass
                    time.sleep(0.5)

                if solved:
                    logger.info("✅ QapTcha slider solved!")
                    self._random_delay(0.5, 1.5)
                    return True

                logger.warning(f"QapTcha slider did not activate on attempt {attempt + 1}")
            except TimeoutException:
                logger.error(f"QapTcha slider not found on page (attempt {attempt + 1}/3)")
            except Exception as e:
                logger.error(f"QapTcha error (attempt {attempt + 1}/3): {e}")

        logger.error("❌ QapTcha slider failed all 3 attempts")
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
            except:
                pass

            if not iframes and not turnstile_container:
                logger.info("No Turnstile widget found on page — continuing")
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

    def login(self, email: str, password: str) -> bool:
        """Log in to all.mmotop.ru"""
        self.last_login_error = ""
        try:
            logger.info(f"Logging in: {email}")
            self._safe_get(self.login_url, max_retries=3, delay_base=2)

            # Check for Cloudflare direct block
            if "Just a moment..." in self.driver.title or "Cloudflare" in self.driver.title:
                self.last_login_error = "Заблокировано Cloudflare (страница входа не загрузилась)"
                logger.error(self.last_login_error)
                return False

            # Wait for email field
            try:
                email_field = WebDriverWait(self.driver, 15).until(
                    EC.presence_of_element_located((By.ID, "user_email"))
                )
            except TimeoutException:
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

    def vote(self, nickname: str, take_screenshot: bool = False) -> dict:
        """
        Perform the voting process for a logged-in account.
        Returns: {"success": bool, "screenshot": path, "error": str}
        """
        result = {"success": False, "screenshot": "", "error": ""}

        try:
            # Navigate to vote page
            logger.info(f"Navigating to vote page: {self.server_url}")
            self._safe_get(self.server_url, max_retries=3, delay_base=3)

            # Check if redirected to profile (means account is not activated)
            if "/profile" in self.driver.current_url:
                logger.warning(f"⚠️ Account is not activated (redirected to profile): {self.driver.current_url}")
                result["error"] = "account_not_activated"
                return result

            # Check if we have already voted today
            page_text = self.driver.page_source
            if "вы сможете проголосовать через" in page_text.lower() or "вы уже голосовали сегодня" in page_text.lower():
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
                            except:
                                pass
                    except:
                        continue
                        
                if not input_field:
                    raise Exception("Nickname input field not found using any selectors")
                
                # Scroll element to center of viewport
                self.driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", input_field)
                self._random_delay(0.5, 1)
                
                # Try to wait until it's clickable
                try:
                    WebDriverWait(self.driver, 5).until(EC.element_to_be_clickable(input_field))
                except:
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
                    except:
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
                self.driver.execute_script("arguments[0].click();", vote_btn)
                logger.info("✅ Vote button clicked via JavaScript!")
                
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

            # Wait for vote to register (polling for success keywords)
            confirmed = False
            success_keywords = [
                "голос принят",
                "вы уже голосовали сегодня",
                "вы сможете проголосовать через",
                "информация о ваших голосах доступна",
                "голос принят на обработку"
            ]
            for _ in range(30):
                page_text = self.driver.page_source.lower()
                if any(keyword in page_text for keyword in success_keywords):
                    logger.info("✅ Vote confirmation detected in page source!")
                    confirmed = True
                    break
                time.sleep(0.3)

            if not confirmed:
                logger.warning("Vote confirmation not detected within timeout, proceeding anyway")


            if take_screenshot:
                ts = datetime.now().strftime("%Y%m%d_%H%M%S")
                nick_clean = nickname.replace(" ", "_")[:20]
                filename = f"vote_{nick_clean}_{ts}.png"
                filepath = os.path.join(SCREENSHOTS_DIR, filename)
                os.makedirs(SCREENSHOTS_DIR, exist_ok=True)
                self.driver.save_screenshot(filepath)
                logger.info(f"✅ Screenshot saved: {filepath}")
                result["screenshot"] = filepath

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

    def run_account(self, email: str, password: str, nickname: str,
                    proxy: str = "", take_screenshot: bool = False,
                    force_proxy_check: bool = True,
                    is_cancelled = None) -> dict:
        """
        Complete voting cycle for one account.
        - Checks proxy first (if provided or assigned)
        - Tries up to 3 different proxies if the first fails
        - Logs in, votes, logs out
        """
        max_attempts = 3 if config.USE_PROXY else 1
        current_proxy = proxy
        tried_proxies = set()
        
        result = {"success": False, "screenshot": "", "error": ""}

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

                # Create browser WITH verified proxy
                self._create_driver(proxy=resolved_proxy or "")

                if resolved_proxy:
                    try:
                        from db.models import update_proxy_last_used
                        update_proxy_last_used(resolved_proxy)
                    except Exception as e:
                        logger.warning(f"Failed to update proxy last_used: {e}")

                # Login
                if not self.login(email, password):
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

                    # Otherwise delete proxy from database
                    if resolved_proxy:
                        try:
                            from db.models import get_db, delete_proxy
                            conn = get_db()
                            row = conn.execute("SELECT id FROM proxies WHERE proxy=?", (resolved_proxy,)).fetchone()
                            if row:
                                delete_proxy(row["id"])
                                logger.info(f"Deleted non-working proxy: {resolved_proxy[:40]}")
                        except Exception as db_err:
                            logger.warning(f"Failed to delete proxy: {db_err}")

                    logger.warning(f"Attempt {attempt + 1} failed: {login_err}. Retrying...")
                    result["error"] = login_err
                    continue

                # Vote (no screenshot by default)
                if is_cancelled and is_cancelled():
                    logger.info("Voting cancelled by user, aborting before vote")
                    self.close()
                    result["error"] = "Отменено пользователем"
                    return result

                vote_res = self.vote(nickname, take_screenshot=take_screenshot)
                if not vote_res["success"]:
                    vote_err = vote_res.get("error", "Vote failed")
                    self.logout()
                    self.close()

                    # Delete proxy from database after vote fail (including unactivated accounts to protect other runs)
                    if resolved_proxy:
                        try:
                            from db.models import get_db, delete_proxy
                            conn = get_db()
                            row = conn.execute("SELECT id FROM proxies WHERE proxy=?", (resolved_proxy,)).fetchone()
                            if row:
                                delete_proxy(row["id"])
                                logger.info(f"Deleted proxy after vote fail: {resolved_proxy[:40]}")
                        except Exception as db_err:
                            logger.warning(f"Failed to delete proxy: {db_err}")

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
                self.logout()
                self.close()
                logger.info(f"=== Finished {email}: success=True ===")
                return result

            except Exception as e:
                run_err = f"Run error: {str(e)[:200]}"
                logger.error(run_err)
                self.close()

                # Delete proxy from database after exception
                if resolved_proxy:
                    try:
                        from db.models import get_db, delete_proxy
                        conn = get_db()
                        row = conn.execute("SELECT id FROM proxies WHERE proxy=?", (resolved_proxy,)).fetchone()
                        if row:
                            delete_proxy(row["id"])
                            logger.info(f"Deleted non-working proxy after exception: {resolved_proxy[:40]}")
                    except Exception as db_err:
                        logger.warning(f"Failed to delete proxy: {db_err}")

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
        from db.models import get_active_accounts, get_working_proxy, get_db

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
                is_cancelled=is_cancelled,
            )

            # Save to DB
            if result["success"]:
                vote_id = add_vote(
                    account_id=account["id"],
                    server_id=config.SERVER_ID,
                    nickname=account.get("nickname", ""),
                    screenshot_path=result.get("screenshot", ""),
                )
                update_account_after_vote(account["id"], success=True, proxy=result.get("proxy", ""))
                result["vote_id"] = vote_id
                result["account_email"] = account["email"]
            else:
                add_vote(
                    account_id=account["id"],
                    server_id=config.SERVER_ID,
                    nickname=account.get("nickname", ""),
                    error=result.get("error", ""),
                )
                update_account_after_vote(account["id"], success=False,
                                          error=result.get("error", ""))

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
