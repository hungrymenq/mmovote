import logging
import os
import threading
from typing import Optional, Dict, Any, Tuple
from patchright.sync_api import sync_playwright, Playwright, BrowserContext, Page

from config import PROFILES_DIR, HEADLESS, CHROMIUM_PATH, BLOCK_IMAGES
from utils.socks_bridge import Socks5HttpBridge

logger = logging.getLogger(__name__)
_BRIDGE_LOCK = threading.Lock()
_CONTEXT_BRIDGES: Dict[int, Socks5HttpBridge] = {}


def _resolve_proxy(proxy: Optional[Dict[str, str]]) -> Optional[Dict[str, Any]]:
    if not proxy:
        return None

    scheme = proxy.get("scheme", "http").lower()
    host = proxy.get("host", "")
    port = proxy.get("port", "")
    username = proxy.get("username") or None
    password = proxy.get("password") or None

    if scheme in ("http", "https"):
        server = f"{scheme}://{host}:{port}"
        result: Dict[str, Any] = {"server": server}
        if username:
            result["username"] = username
        if password:
            result["password"] = password
        return result

    if scheme in ("socks5", "socks5h"):
        result = {"server": f"{scheme}://{host}:{port}"}
        if username:
            result["username"] = username
        if password:
            result["password"] = password
        return result

    raise ValueError(f"Неподдерживаемый тип прокси: {scheme}")


def _prepare_browser_proxy(proxy: Optional[Dict[str, str]]) -> Tuple[Optional[Dict[str, Any]], Optional[Socks5HttpBridge]]:
    if not proxy:
        return None, None
    scheme = proxy.get("scheme", "http").lower()
    if scheme in ("socks5", "socks5h"):
        bridge = Socks5HttpBridge(
            socks_host=proxy.get("host", ""),
            socks_port=int(proxy.get("port", 1080)),
            username=proxy.get("username") or "",
            password=proxy.get("password") or "",
        ).start()
        return {"server": bridge.local_url}, bridge
    return _resolve_proxy(proxy), None


def _should_abort_image_request(resource_type: str, url: str) -> bool:
    """Блокирует обычные изображения, но не трогает Cloudflare Turnstile и data: URI."""
    if resource_type != "image":
        return False
    lower = (url or "").lower()
    if lower.startswith("data:"):
        return False
    if "challenges.cloudflare.com" in lower or "turnstile" in lower:
        return False
    return True


def create_browser(
    proxy: Optional[Dict[str, str]] = None,
    headless: Optional[bool] = None,
    user_agent: Optional[str] = None,
    viewport: Optional[Dict[str, int]] = None,
    chromium_path: Optional[str] = None,
    user_data_dir: Optional[str] = None,
    block_images: Optional[bool] = None,
) -> Tuple[Playwright, BrowserContext, Page]:
    if headless is None:
        headless = HEADLESS
    if block_images is None:
        block_images = BLOCK_IMAGES

    playwright = sync_playwright().start()

    args = [
        "--no-sandbox",
        "--disable-setuid-sandbox",
        "--disable-dev-shm-usage",
        "--disable-accelerated-2d-canvas",
        "--no-first-run",
        "--no-zygote",
        "--disable-gpu",
        "--disable-blink-features=AutomationControlled",
    ]
    if block_images:
        args.append("--blink-settings=imagesEnabled=false")

    launch_options: Dict[str, Any] = {
        "headless": headless,
        "args": args,
    }

    resolved_proxy, bridge = _prepare_browser_proxy(proxy)
    if resolved_proxy:
        launch_options["proxy"] = resolved_proxy

    if chromium_path or CHROMIUM_PATH:
        launch_options["executable_path"] = chromium_path or CHROMIUM_PATH

    context_options: Dict[str, Any] = {}
    if user_agent:
        context_options["user_agent"] = user_agent
    if viewport:
        context_options["viewport"] = viewport
    else:
        # Размер окна браузера по умолчанию для стабильной работы
        context_options["viewport"] = {"width": 1600, "height": 900}

    try:
        if user_data_dir:
            os.makedirs(user_data_dir, exist_ok=True)
            context = playwright.chromium.launch_persistent_context(
                user_data_dir=user_data_dir,
                **launch_options,
                **context_options,
            )
        else:
            browser = playwright.chromium.launch(**launch_options)
            context = browser.new_context(**context_options)
    except Exception:
        if bridge is not None:
            bridge.stop()
        try:
            playwright.stop()
        except Exception:
            pass
        raise

    if bridge is not None:
        with _BRIDGE_LOCK:
            _CONTEXT_BRIDGES[id(context)] = bridge

    context.add_init_script("""
        Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
        Object.defineProperty(navigator, 'plugins', { get: () => [1, 2, 3, 4, 5] });
        Object.defineProperty(navigator, 'languages', { get: () => ['ru-RU', 'ru', 'en-US', 'en'] });
        window.chrome = { runtime: {} };
        const originalQuery = window.navigator.permissions.query;
        window.navigator.permissions.query = (parameters) => (
            parameters.name === 'notifications'
                ? Promise.resolve({ state: Notification.permission })
                : originalQuery(parameters)
        );
    """)

    if block_images:
        def _route_handler(route):
            try:
                req = route.request
                if _should_abort_image_request(req.resource_type, req.url):
                    route.abort()
                else:
                    route.continue_()
            except Exception:
                pass

        context.route("**/*", _route_handler)

    context.set_default_timeout(30000)
    context.set_default_navigation_timeout(30000)

    page = context.new_page()

    return playwright, context, page


def close_browser(playwright: Playwright, context: BrowserContext) -> None:
    bridge = None
    if context is not None:
        with _BRIDGE_LOCK:
            bridge = _CONTEXT_BRIDGES.pop(id(context), None)
    try:
        context.close()
    except Exception:
        pass
    try:
        playwright.stop()
    except Exception:
        pass
    if bridge is not None:
        try:
            bridge.stop()
        except Exception:
            pass
