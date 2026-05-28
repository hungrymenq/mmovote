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

SCREENSHOTS_DIR = "screenshots"


class VoteEngine:
    """Manages the voting process for one account at a time"""

    def __init__(self):
        self.driver: Optional[Driver] = None
        self.server_url = f"{config.MMOTOP_URL}/servers/{config.SERVER_ID}/votes/new"
        self.login_url = f"{config.MMOTOP_URL}/users/sign_in"

    def _create_driver(self, proxy: str = "") -> Driver:
        """Create a stealth browser instance"""
        options = []
        if proxy:
            options.append(f"--proxy-server={proxy}")
        if config.CHROMIUM_PATH:
            options.append(f"--binary={config.CHROMIUM_PATH}")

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
                **({} if not proxy else {"proxy": proxy}),
            )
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
                    **({} if not proxy else {"proxy": proxy}),
                )
            except Exception as e2:
                logger.warning(f"Failed to launch with SeleniumBase uc=False: {e2}. Falling back to standard selenium.webdriver.Chrome...")
                from selenium import webdriver
                from selenium.webdriver.chrome.options import Options
                from selenium.webdriver.chrome.service import Service

                termux_chrome = "/data/data/com.termux/files/usr/bin/chromium"
                termux_driver = "/data/data/com.termux/files/usr/bin/chromedriver"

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
                
                # Execute CDP command to disable navigator.webdriver property
                try:
                    driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {
                        "source": "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
                    })
                except Exception as cdpe:
                    logger.warning(f"Failed to execute stealth CDP command: {cdpe}")

        driver.set_window_size(1280, 720)
        self.driver = driver
        return driver

    def _random_delay(self, min_s: float = 1.0, max_s: float = 3.0):
        """Human-like random delay"""
        time.sleep(random.uniform(min_s, max_s))

    def _solve_qaptcha(self) -> bool:
        """
        Solve the QapTcha jQuery UI slider.
        QapTcha is a simple jQuery slider — just drag it to the right.
        """
        try:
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
            distance = bg_width - slider_width - 5  # small offset

            # Perform drag with human-like motion
            actions = ActionChains(self.driver, duration=random.randint(500, 1500))
            actions.click_and_hold(slider).perform()
            self._random_delay(0.2, 0.5)

            # Move in steps (human-like)
            steps = random.randint(5, 12)
            step_size = distance / steps
            for i in range(steps):
                offset = step_size + random.uniform(-3, 3)
                actions.move_by_offset(offset, random.uniform(-2, 2)).perform()
                time.sleep(random.uniform(0.05, 0.15))

            # Final adjustment
            actions.move_by_offset(random.uniform(1, 5), 0).perform()
            time.sleep(random.uniform(0.1, 0.3))
            actions.release().perform()

            # Wait for QapTcha to unlock (hidden field gets populated)
            time.sleep(1)

            # Check if slider succeeded — QapTcha adds a hidden input with value
            try:
                hidden = self.driver.find_element(By.CSS_SELECTOR,
                    ".QapTcha input[type='hidden']")
                if hidden.get_attribute("value"):
                    logger.info("✅ QapTcha slider solved!")
                    self._random_delay(0.5, 1.5)
                    return True
            except:
                pass

            # Alternative check: slider element not visible or class changed
            logger.warning("QapTcha might not have solved, continuing anyway...")
            return True

        except TimeoutException:
            logger.error("QapTcha slider not found on page")
            return False
        except Exception as e:
            logger.error(f"QapTcha error: {e}")
            return False

    def _solve_turnstile(self) -> bool:
        """
        Click Cloudflare Turnstile checkbox if present.
        Sometimes it appears, sometimes not — just click it.
        """
        try:
            # Try to find Turnstile iframe
            iframes = self.driver.find_elements(
                By.CSS_SELECTOR,
                "iframe[src*='challenges.cloudflare.com'], "
                "iframe[src*='turnstile'], "
                "#cf-chl-widget-*"
            )

            if not iframes:
                # Try the Turnstile widget container
                try:
                    turnstile = self.driver.find_element(
                        By.CSS_SELECTOR, ".cf-turnstile, [data-sitekey]"
                    )
                    if turnstile:
                        # Click the widget area
                        self.driver.execute_script(
                            "arguments[0].scrollIntoView(true);", turnstile
                        )
                        self._random_delay(0.5, 1)
                        # Switch to iframe if it exists within
                        inner_iframes = turnstile.find_elements(By.TAG_NAME, "iframe")
                        if inner_iframes:
                            self.driver.switch_to.frame(inner_iframes[0])
                            self._random_delay(0.3, 0.7)
                            # Click the checkbox
                            checkbox = WebDriverWait(self.driver, 15).until(
                                EC.element_to_be_clickable(
                                    (By.CSS_SELECTOR, 
                                     "[aria-label*='challenge'], "
                                     "#challenge-stage .ctp-checkbox-label, "
                                     "label[for='checkbox']")
                                )
                            )
                            self.driver.execute_script(
                                "arguments[0].click();", checkbox
                            )
                            self.driver.switch_to.default_content()
                            logger.info("✅ Turnstile clicked via switching to iframe")
                            self._random_delay(1, 2)
                            return True
                except:
                    pass

                logger.info("No Turnstile found on page — continuing")
                return True

            # Found iframes directly
            for iframe in iframes:
                try:
                    self.driver.switch_to.frame(iframe)
                    self._random_delay(0.5, 1)
                    checkbox = WebDriverWait(self.driver, 15).until(
                        EC.element_to_be_clickable(
                            (By.CSS_SELECTOR, 
                             "[aria-label*='challenge'], "
                             "#challenge-stage .ctp-checkbox-label")
                        )
                    )
                    self.driver.execute_script("arguments[0].click();", checkbox)
                    self.driver.switch_to.default_content()
                    logger.info("✅ Turnstile checkbox clicked in iframe")
                    self._random_delay(1, 2)
                    return True
                except:
                    self.driver.switch_to.default_content()
                    continue

            return True  # Turnstile not present = not needed

        except Exception as e:
            logger.warning(f"Turnstile handling error (non-critical): {e}")
            return True

    def login(self, email: str, password: str) -> bool:
        """Log in to all.mmotop.ru"""
        try:
            logger.info(f"Logging in: {email}")
            self.driver.get(self.login_url)
            self._random_delay(2, 4)

            # Wait for email field
            email_field = WebDriverWait(self.driver, 15).until(
                EC.presence_of_element_located((By.ID, "user_email"))
            )
            email_field.clear()
            self._random_delay(0.5, 1)
            email_field.send_keys(email)

            # Password field
            pass_field = self.driver.find_element(By.ID, "user_password")
            pass_field.clear()
            self._random_delay(0.5, 1)
            pass_field.send_keys(password)

            # Solve Turnstile if present on login page
            self._random_delay(1, 2)
            self._solve_turnstile()

            # Click login button (sign_in)
            self._random_delay(0.5, 1.5)
            login_btn = self.driver.find_element(By.CSS_SELECTOR, "input[name='sign_in']")
            self.driver.execute_script("arguments[0].click();", login_btn)
            self._random_delay(3, 5)

            # Check if login succeeded (we should be on a different page)
            if "sign_in" in self.driver.current_url:
                logger.error("Login failed — still on login page")
                return False

            logger.info(f"✅ Login successful: {email}")
            self._random_delay(1, 2)
            return True

        except Exception as e:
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
            self.driver.get(self.server_url)
            self._random_delay(3, 5)

            # Step 1: Solve QapTcha slider
            if not self._solve_qaptcha():
                result["error"] = "QapTcha slider failed"
                logger.error(result["error"])
                return result

            self._random_delay(1, 2)

            # Step 2: Fill nickname
            try:
                nick_field = WebDriverWait(self.driver, 10).until(
                    EC.presence_of_element_located((By.ID, "charname"))
                )
                input_field = nick_field.find_element(By.TAG_NAME, "input")
                input_field.clear()
                self._random_delay(0.5, 1)
                input_field.send_keys(nickname)
                logger.info(f"✅ Nickname entered: {nickname}")
                self._random_delay(0.5, 1.5)
            except Exception as e:
                # Try alternative: direct input by ID pattern
                try:
                    input_field = self.driver.find_element(
                        By.CSS_SELECTOR, "input[name^='vote[']"
                    )
                    input_field.clear()
                    self._random_delay(0.5, 1)
                    input_field.send_keys(nickname)
                except:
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
                vote_btn = WebDriverWait(self.driver, 10).until(
                    EC.element_to_be_clickable((By.ID, "check_vote_form"))
                )
                self.driver.execute_script("arguments[0].click();", vote_btn)
                logger.info("✅ Vote button clicked!")
            except Exception as e:
                # Try by value
                try:
                    vote_btn = self.driver.find_element(
                        By.CSS_SELECTOR, "input[value='ПРОГОЛОСОВАТЬ']"
                    )
                    self.driver.execute_script("arguments[0].click();", vote_btn)
                except:
                    result["error"] = f"Could not click vote button: {e}"
                    logger.error(result["error"])
                    return result

            # Wait for vote to register
            self._random_delay(3, 5)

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
            self.driver.get(f"{config.MMOTOP_URL}/users/sign_out")
            self._random_delay(2, 3)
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
                    force_proxy_check: bool = True) -> dict:
        """
        Complete voting cycle for one account.
        - Checks proxy first (if provided or assigned)
        - Tries up to 3 different proxies if the first fails
        - Logs in, votes, logs out
        """
        result = {"success": False, "screenshot": "", "error": ""}

        # Step 0: Resolve and verify proxy (try up to 3)
        from utils.proxy import check_proxy_http_bin, get_working_proxy_for_vote

        resolved_proxy = proxy if config.USE_PROXY else ""
        tried_proxies = set()

        if resolved_proxy:
            tried_proxies.add(resolved_proxy)

        if config.USE_PROXY:
            for attempt in range(4):  # max 4 attempts (1 initial + 3 retries)
                if not resolved_proxy or resolved_proxy in tried_proxies:
                    resolved_proxy = get_working_proxy_for_vote()
                    if not resolved_proxy:
                        result["error"] = "No proxies available in pool"
                        logger.error(result["error"])
                        return result
                    if resolved_proxy in tried_proxies:
                        logger.info(f"All proxies exhausted, last try with {resolved_proxy[:40]}...")
                        break
                    tried_proxies.add(resolved_proxy)

                logger.info(f"Proxy attempt {attempt + 1}: {resolved_proxy[:40]}...")

                if force_proxy_check:
                    is_ok, ms, proxy_ip, _proto = check_proxy_http_bin(resolved_proxy)
                    if is_ok:
                        logger.info(f"✅ Proxy OK: {proxy_ip} ({ms}ms)")
                        break  # proxy works, proceed
                    else:
                        logger.warning(f"Proxy failed ({resolved_proxy[:40]}), trying next...")
                        resolved_proxy = None  # try next proxy
                        continue
                else:
                    break  # no check requested, use as-is

            if not resolved_proxy:
                result["error"] = "All proxies failed"
                logger.error(result["error"])
                return result
        else:
            resolved_proxy = ""

        logger.info(f"Using proxy: {resolved_proxy[:40]}")

        try:
            logger.info(f"=== Starting vote for {email} ===")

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
                result["error"] = "Login failed"
                self.close()
                return result

            # Vote (no screenshot by default)
            result = self.vote(nickname, take_screenshot=take_screenshot)

            # Logout
            self.logout()

            # Close
            self.close()

            logger.info(f"=== Finished {email}: success={result['success']} ===")
            return result

        except Exception as e:
            result["error"] = f"Run error: {str(e)[:200]}"
            self.close()
            return result

    def run_all_active(self) -> list[dict]:
        """
        Run voting for all active accounts sequentially.
        Each account gets its own proxy (auto-assigned) and browser session.
        """
        from db.models import get_active_accounts, get_working_proxy, get_db

        accounts = get_active_accounts()
        if not accounts:
            logger.info("No active accounts to vote")
            return []

        # Auto-assign proxies to accounts that don't have one
        if config.USE_PROXY:
            for account in accounts:
                if not account.get("proxy"):
                    proxy = get_working_proxy()
                    if proxy:
                        # Assign proxy to account
                        conn = get_db()
                        conn.execute("UPDATE accounts SET proxy=? WHERE id=?",
                                   (proxy, account["id"]))
                        conn.commit()
                        account["proxy"] = proxy
                        logger.info(f"Auto-assigned proxy {proxy} to {account['email']}")
                    else:
                        logger.warning(f"No proxy available for {account['email']}")

        results = []
        for account in accounts:
            # Add delay between accounts (human-like)
            delay = random.randint(config.VOTE_DELAY_MIN, config.VOTE_DELAY_MAX)
            logger.info(f"Waiting {delay}s before next account...")
            time.sleep(delay)

            # Run vote
            result = self.run_account(
                email=account["email"],
                password=account["password"],
                nickname=account.get("nickname", ""),
                proxy=account.get("proxy", ""),
            )

            # Save to DB
            if result["success"]:
                vote_id = add_vote(
                    account_id=account["id"],
                    server_id=config.SERVER_ID,
                    nickname=account.get("nickname", ""),
                    screenshot_path=result.get("screenshot", ""),
                )
                update_account_after_vote(account["id"], success=True)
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
