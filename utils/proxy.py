"""
Proxy management: check, format, rotate, scrape free HTTP/HTTPS proxies
"""
import re
import time
import random
import logging
import requests
import threading
import ipaddress
from typing import Optional, List

import config
from utils.proxy_budget import bounded_proxy_search, current_budget, proxy_budget_scope, ProxyBudgetExceeded
from db.models import (
    add_proxy as db_add_proxy,
    close_db,
    get_now,
    get_proxies as db_get_proxies,
    reserve_next_working_proxy,
    reserve_working_proxy_for_check,
    reserve_proxy,
    update_proxy_status,
    delete_proxy,
    get_all_accounts,
    add_log,
    record_proxy_exit_ip,
    claim_proxy_exit_ip,
    reserve_proxy_exit_ip,
    release_proxy,
)

logger = logging.getLogger("mmovote.proxy")

# Mutex: one thread at a time searches/reserves a proxy.
# Prevents concurrent threads from colliding on SQLite BEGIN IMMEDIATE
# and from scraping the same GitHub lists in parallel during voting.
_proxy_search_lock = threading.Lock()


def redact_proxy(proxy_str: str) -> str:
    """Скрыть логин и пароль прокси для логов и уведомлений."""
    value = (proxy_str or "").strip()
    if "@" not in value:
        return value
    auth, endpoint = value.rsplit("@", 1)
    scheme = auth.split("://", 1)[0] if "://" in auth else "proxy"
    return f"{scheme}://***:***@{endpoint}"


PROXY_PATTERNS = [
    r'^(?:(https?|socks5)://)?([^:@\s]+):([^@\s]+)@([^:\s]+):(\d+)$',
    r'^(https?|socks5)://([^:\s]+):(\d+)$',
    r'^([^:@\s]+):(\d+)$',
    r'^([^:\s]+):(\d+):([^:\s]+):([^\s]+)$',
]

# Port → most likely protocol (used when parsing bare ip:port)
PORT_PROTOCOL_HINTS = {
    80: 'http', 8080: 'http', 3128: 'http', 8888: 'http',
    8000: 'http', 8081: 'http', 9090: 'http', 9999: 'http',
    8118: 'http', 8082: 'http', 443: 'http',
    1080: 'socks5', 1081: 'socks5', 9050: 'socks5',
    4145: 'socks5', 4153: 'socks5',
    10800: 'socks5', 1025: 'socks5',
}


def _guess_protocol(host: str, port: int) -> str:
    """Guess proxy protocol from port number. Default: http"""
    return PORT_PROTOCOL_HINTS.get(port, 'http')


def _is_private_or_reserved(host: str) -> bool:
    """Проверяет, является ли хост приватным, зарезервированным, локальным или тестовым IP."""
    try:
        ip = ipaddress.ip_address(str(host or "").strip())
    except ValueError:
        return False
    return bool(
        ip.is_private
        or ip.is_reserved
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_unspecified
    )


def _append_scraped_lines(proxies: List[str], body: str, proto: str) -> int:
    """Добавляет валидные публичные host:port из текстового списка и возвращает число добавленных."""
    before = len(proxies)
    for line in body.strip().split('\n'):
        line = line.strip().rstrip('\r')
        if line and ':' in line and len(line.split(':')) == 2:
            host_part = line.split(':', 1)[0].strip()
            if not _is_private_or_reserved(host_part):
                proxies.append(f"{proto}://{line}")
    return len(proxies) - before


_DIRECT_PUBLIC_IP = ""
_DIRECT_PUBLIC_IP_AT = 0.0


def refresh_direct_public_ip(ttl_sec: float = 300.0) -> str:
    """Кэширует собственный публичный IP хоста для отсечения прозрачных (transparent) прокси."""
    global _DIRECT_PUBLIC_IP, _DIRECT_PUBLIC_IP_AT
    now_m = time.monotonic()
    if _DIRECT_PUBLIC_IP and (now_m - _DIRECT_PUBLIC_IP_AT) < ttl_sec:
        return _DIRECT_PUBLIC_IP
    try:
        r = requests.get("https://api.ipify.org", timeout=4)
        if r.status_code == 200:
            ip_val = str(ipaddress.ip_address((r.text or "").strip()))
            if not _is_private_or_reserved(ip_val):
                _DIRECT_PUBLIC_IP = ip_val
                _DIRECT_PUBLIC_IP_AT = now_m
                return _DIRECT_PUBLIC_IP
    except Exception:
        pass
    return _DIRECT_PUBLIC_IP


def _extract_public_ip(response: requests.Response) -> str:
    """Извлечь и проверить публичный внешний IP; отклоняет мульти-IP (X-Forwarded-For) ответы."""
    candidates = []
    text = (response.text or "").strip()
    if text:
        candidates.append(text)
    try:
        payload = response.json()
        if isinstance(payload, dict):
            candidates.extend([payload.get("ip", ""), payload.get("origin", "")])
    except Exception:
        pass

    found_ips = []
    seen = set()
    for candidate in candidates:
        for part in str(candidate).replace(",", " ").split():
            value = part.strip("[]{}\"'")
            try:
                ip_obj = ipaddress.ip_address(value)
                ip_str = str(ip_obj)
                if ip_str not in seen:
                    seen.add(ip_str)
                    found_ips.append(ip_str)
            except ValueError:
                continue

    if len(found_ips) != 1:
        return ""
    if _is_private_or_reserved(found_ips[0]):
        return ""
    return found_ips[0]


def parse_proxy(proxy_str: str) -> Optional[dict]:
    """Parse HTTP/HTTPS/SOCKS5 proxy string into components."""
    if not proxy_str or not isinstance(proxy_str, str):
        return None
    proxy_str = proxy_str.strip()
    if not proxy_str:
        return None

    # GoLogin free proxy format check (HTTP/HTTPS/SOCKS5)
    gologin_match = re.search(
        r'\b(socks5|https?)\s+(?:\w+\s+)?(\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}:\d+)\b',
        proxy_str,
        re.IGNORECASE,
    )
    if gologin_match:
        proto = gologin_match.group(1).lower()
        addr = gologin_match.group(2)
        proxy_str = f"{proto}://{addr}"

    if "://" in proxy_str:
        scheme = proxy_str.split("://", 1)[0].lower()
        if scheme == "socks5h":
            scheme = "socks5"
            proxy_str = "socks5://" + proxy_str.split("://", 1)[1]
        if scheme not in ("http", "https", "socks5"):
            return None

    for idx, pattern in enumerate(PROXY_PATTERNS):
        m = re.match(pattern, proxy_str, re.IGNORECASE)
        if not m:
            continue
        groups = m.groups()
        if idx == 0:
            host, port_str, user, pwd = groups[3], groups[4], groups[1], groups[2]
            port = int(port_str)
            proto = (groups[0] or _guess_protocol(host, port)).lower()
        elif idx == 1:
            proto, host, port_str, user, pwd = groups[0].lower(), groups[1], groups[2], '', ''
            port = int(port_str)
        elif idx == 2:
            host, port_str, user, pwd = groups[0], groups[1], '', ''
            port = int(port_str)
            proto = _guess_protocol(host, port)
        else:
            host, port_str, user, pwd = groups[0], groups[1], groups[2], groups[3]
            port = int(port_str)
            proto = _guess_protocol(host, port)

        if port < 1 or port > 65535 or proto not in ("http", "https", "socks5"):
            return None

        if _is_private_or_reserved(host):
            logger.debug(f"Прокси с приватным/зарезервированным IP отклонён: {host}:{port}")
            return None

        formatted = f"{proto}://{user}:{pwd}@{host}:{port}" if user else f"{proto}://{host}:{port}"
        return dict(type=proto, host=host, port=port, user=user, pass_=pwd, str=formatted)
    return None


def _verify_mmotop_reachability(proxies: dict, timeout_s: float) -> tuple[bool, int]:
    """Проверить, что прокси реально открывает HTTPS all.mmotop.ru без заглушек и обрывов TLS."""
    try:
        conn_timeout = min(4.0, float(timeout_s))
        start = time.time()
        resp = requests.get(
            f"{config.MMOTOP_URL}/users/sign_in",
            proxies=proxies,
            timeout=(conn_timeout, float(timeout_s)),
        )
        mm_elapsed = int((time.time() - start) * 1000)
        if getattr(resp, "status_code", 500) >= 500:
            return False, mm_elapsed
        raw_url = getattr(resp, "url", None)
        if isinstance(raw_url, str):
            url_l = raw_url.lower()
            text_l = (getattr(resp, "text", "") or "")[:4000].lower()
            headers_l = str(getattr(resp, "headers", "") or "").lower()
            if (
                "mmotop" not in url_l
                and "mmotop" not in text_l
                and "cloudflare" not in text_l
                and "cloudflare" not in headers_l
                and "cf-ray" not in headers_l
            ):
                return False, mm_elapsed
        return True, mm_elapsed
    except ProxyBudgetExceeded:
        raise
    except Exception:
        return False, 0


def _mark_proxy_failed_if_present(normalized_str: str, raw_proxy: str = "") -> None:
    try:
        from db.models import get_db
        conn = get_db()
        row = conn.execute("SELECT id FROM proxies WHERE proxy=?", (normalized_str,)).fetchone()
        if not row and raw_proxy and raw_proxy != normalized_str:
            row = conn.execute("SELECT id FROM proxies WHERE proxy=?", (raw_proxy,)).fetchone()
        if row:
            update_proxy_status(row["id"], "failed")
    except Exception as db_err:
        logger.debug(f'Не удалось пометить прокси failed в БД: {db_err}')


def check_proxy(proxy_str: str, timeout: int = 10, *, save_to_pool: bool = True, update_db: bool = True,
                verify_mmotop: bool = False, max_latency_ms: Optional[int] = None) -> tuple:
    """
    Test if HTTP/HTTPS proxy works using fast public IP endpoints.

    Returns: (is_working: bool, response_time_ms: int, ip: str, protocol: str)
    """
    budget = current_budget()
    if budget:
        budget.take()
    parsed = parse_proxy(proxy_str)
    if not parsed:
        return False, 0, "", ""

    proto = parsed['type']
    base_host = parsed['host']
    base_port = parsed['port']
    base_user = parsed['user']
    base_pass = parsed['pass_']
    normalized_str = parsed['str']

    if _is_private_or_reserved(base_host):
        logger.warning(f"Прокси {redact_proxy(normalized_str)} — private/reserved IP, отклонён")
        return False, 0, "", ""

    test_urls = [
        "https://api.ipify.org",
        "https://httpbin.org/ip",
    ]

    req_proto = "socks5h" if proto == "socks5" else proto
    if base_user:
        test_str = f"{req_proto}://{base_user}:{base_pass}@{base_host}:{base_port}"
    else:
        test_str = f"{req_proto}://{base_host}:{base_port}"

    proxies = {"http": test_str, "https": test_str}

    for test_url in test_urls:
        req_timeout = budget.timeout(timeout) if budget else timeout
        connect_timeout = min(4.0, float(req_timeout))
        try:
            start = time.time()
            resp = requests.get(test_url, proxies=proxies, timeout=(connect_timeout, req_timeout))
            elapsed = int((time.time() - start) * 1000)
            if resp.status_code == 200:
                ip = _extract_public_ip(resp)
                if not ip:
                    logger.debug(f'Сервис проверки прокси не вернул корректный внешний IP: {test_url}')
                    continue
                if _DIRECT_PUBLIC_IP and ip == _DIRECT_PUBLIC_IP:
                    logger.warning(f'Прокси {redact_proxy(normalized_str)} не анонимен (совпадает с реальным IP хоста)')
                    if update_db:
                        _mark_proxy_failed_if_present(normalized_str, proxy_str)
                    return False, elapsed, "", ""
                if max_latency_ms and elapsed > max_latency_ms:
                    logger.debug(f'Прокси слишком медленный ({elapsed}ms > {max_latency_ms}ms): {redact_proxy(normalized_str)}')
                    if update_db:
                        _mark_proxy_failed_if_present(normalized_str, proxy_str)
                    return False, elapsed, "", ""
                if verify_mmotop:
                    mm_timeout = budget.timeout(6) if budget else 6
                    mm_ok, mm_elapsed = _verify_mmotop_reachability(proxies, mm_timeout)
                    if not mm_ok:
                        logger.debug(f'Прокси не открывает MMOTOP: {redact_proxy(normalized_str)}')
                        if update_db:
                            _mark_proxy_failed_if_present(normalized_str, proxy_str)
                        return False, elapsed, "", ""
                    if mm_elapsed > 0:
                        elapsed = mm_elapsed
                logger.debug(f'Прокси работает через {proto}: {ip} ({elapsed}ms)')
                if update_db:
                    try:
                        from db.models import get_db
                        conn = get_db()
                        row = conn.execute("SELECT id FROM proxies WHERE proxy=?", (normalized_str,)).fetchone()
                        if not row and proxy_str != normalized_str:
                            row = conn.execute("SELECT id FROM proxies WHERE proxy=?", (proxy_str,)).fetchone()
                        if row:
                            update_proxy_status(row["id"], "working", elapsed)
                        elif save_to_pool:
                            conn.execute("BEGIN IMMEDIATE")
                            conn.execute(
                                "INSERT OR IGNORE INTO proxies (proxy, type, status, last_checked, score) "
                                "VALUES (?, ?, 'working', ?, 1)",
                                (normalized_str, proto, get_now().isoformat())
                            )
                            conn.commit()
                    except Exception as db_err:
                        logger.debug(f'Не удалось обновить статус прокси в БД: {db_err}')
                return True, elapsed, ip, proto
        except ProxyBudgetExceeded:
            raise
        except (requests.exceptions.ProxyError, requests.exceptions.ConnectTimeout, requests.exceptions.SSLError):
            # Если не удалось подключиться к самому прокси/SSL — второй URL пробовать бессмысленно.
            break
        except Exception:
            continue

    return False, 0, "", ""


def import_proxies_from_text(text: str) -> tuple:
    """Import HTTP/HTTPS addresses from multiline text. Returns (added, failed)"""
    added = 0
    failed = 0
    for line in text.strip().split('\n'):
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        parsed = parse_proxy(line)
        if parsed and db_add_proxy(parsed['str'], parsed['type']):
            added += 1
        else:
            failed += 1
    return added, failed


@bounded_proxy_search
def get_working_proxy_for_vote() -> Optional[str]:
    """Взять подготовленный адрес или проверить ограниченную порцию без сбора списков."""
    from db.models import get_db
    from concurrent.futures import ThreadPoolExecutor
    budget = current_budget()
    budget.timeout(8)
    if budget.remaining <= 0:
        raise ProxyBudgetExceeded('Достигнут предел проверок прокси; задача отложена')
    if not _proxy_search_lock.acquire(timeout=max(0.01, budget.deadline - time.monotonic())):
        return None
    try:
        proxy = reserve_next_working_proxy(strict_24h=True, minutes=15)
        if proxy:
            return proxy
        conn = get_db()
        # Одна проверка остаётся на обязательную актуальную проверку выбранного адреса.
        while budget.remaining > 1:
            budget.timeout(8)
            batch = conn.execute("""
                SELECT id,proxy FROM proxies WHERE status IN ('untested','failed')
                  AND type IN ('http','https','socks5')
                  AND (next_check_at IS NULL OR next_check_at<=?)
                  AND proxy NOT IN (
                      SELECT proxy FROM accounts
                      WHERE proxy IS NOT NULL AND proxy != '' AND deleted_at IS NULL AND status != 'deleted'
                  )
                ORDER BY CASE WHEN status='untested' THEN 0 ELSE 1 END,score DESC,id
                LIMIT ?
            """, (get_now().isoformat(), min(10, budget.remaining - 1))).fetchall()
            if not batch:
                break

            def check(row):
                with proxy_budget_scope(budget):
                    try:
                        return row, check_proxy(
                            row['proxy'],
                            timeout=6,
                            update_db=False,
                            verify_mmotop=bool(getattr(config, "PROXY_VERIFY_MMOTOP", True)),
                            max_latency_ms=int(getattr(config, "PROXY_MAX_LATENCY_MS", 5500)),
                        )
                    except ProxyBudgetExceeded:
                        return row, None
                    finally:
                        close_db()

            with ThreadPoolExecutor(max_workers=min(10, len(batch))) as pool:
                checked = list(pool.map(check, batch))
            for row, result in checked:
                if result is None:
                    continue
                ok, ms, ip, _protocol = result
                update_proxy_status(row['id'], 'working' if ok else 'failed', ms)
                if ok:
                    record_proxy_exit_ip(row['proxy'], ip)
            proxy = reserve_next_working_proxy(strict_24h=True, minutes=15)
            if proxy:
                return proxy
        logger.warning('Нет подготовленного безопасного прокси; подбор отложен до следующего запуска')
        return None
    finally:
        _proxy_search_lock.release()


def get_working_proxy_for_check() -> Optional[str]:
    """Получить прокси для входа/чтения без требования нового дневного IP."""
    with _proxy_search_lock:
        proxy = reserve_working_proxy_for_check(minutes=15)
    if proxy:
        return proxy
    return get_working_proxy_for_vote()


def assign_proxy_to_account(account_id: int, proxy_str: str) -> bool:
    """Assign a specific HTTP/HTTPS proxy to an account."""
    parsed = parse_proxy(proxy_str)
    if not parsed:
        return False
    normalized = parsed['str']
    from db.models import get_db
    conn = get_db()
    try:
        conn.execute("UPDATE accounts SET proxy=? WHERE id=?", (normalized, account_id))
        conn.commit()
        add_log(account_id, "proxy_assigned", redact_proxy(normalized)[:50])
        return True
    except Exception:
        return False


def scrape_geonode_proxies() -> List[str]:
    """
    Scrape free HTTP/HTTPS/SOCKS5 proxies from geonode.com and fallback lists.
    Returns list of proxy strings.
    """
    proxies = []

    # Source 1: Geonode API
    try:
        url = "https://proxylist.geonode.com/api/proxy-list"
        params = {
            "limit": 50,
            "page": 1,
            "sort_by": "lastChecked",
            "sort_type": "desc",
            "protocols": "http,https,socks5",
        }
        resp = requests.get(url, params=params, timeout=15)
        if resp.status_code == 200:
            data = resp.json()
            for item in data.get("data", []):
                ip = item.get("ip", "")
                port = item.get("port", "")
                protocols = [
                    str(p).lower()
                    for p in (item.get("protocols") or ["http"])
                    if str(p).lower() in ("http", "https", "socks5")
                ]
                if ip and port and protocols and not _is_private_or_reserved(ip):
                    pref = "socks5" if "socks5" in protocols else protocols[0]
                    proxies.append(f"{pref}://{ip}:{port}")
            if proxies:
                logger.info(f'Geonode API: {len(proxies)} адресов')
                return proxies
    except Exception as e:
        logger.warning(f'Geonode API ошибка: {e}')

    # Source 2: Geonode HTML page (free-proxy-list)
    try:
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
        }
        resp = requests.get(
            "https://geonode.com/free-proxy-list",
            headers=headers,
            timeout=15
        )
        if resp.status_code == 200:
            html = resp.text
            ip_port_pattern = re.compile(
                r'<tr[^>]*>.*?<td[^>]*>(\d+\.\d+\.\d+\.\d+)</td>'
                r'.*?<td[^>]*>(\d+)</td>.*?'
                r'<td[^>]*>([^<]+)</td>',
                re.DOTALL
            )
            for match in ip_port_pattern.finditer(html):
                ip = match.group(1)
                port = match.group(2)
                proto = match.group(3).strip().lower()
                if proto.startswith("socks5"):
                    proto = "socks5"
                elif proto.startswith("https"):
                    proto = "https"
                elif proto.startswith("http"):
                    proto = "http"
                else:
                    continue
                if not _is_private_or_reserved(ip):
                    proxies.append(f"{proto}://{ip}:{port}")

            json_pattern = re.search(
                r'{"ip":\s*"(\d+\.\d+\.\d+\.\d+)"[^}]*"port":\s*(\d+)[^}]*"protocols":\s*\["([^"]+)"',
                html
            )
            if not proxies and not json_pattern:
                simple_pattern = re.findall(
                    r'(\d+\.\d+\.\d+\.\d+):(\d+)',
                    html
                )
                for ip, port in set(simple_pattern):
                    if int(port) in (80, 8080, 3128, 1080, 8888, 9999, 4153):
                        proto = _guess_protocol(ip, int(port))
                        proxies.append(f"{proto}://{ip}:{port}")

        if proxies:
            proxies = list(set(proxies))
            logger.info(f'Geonode HTML: {len(proxies)} адресов')
            return proxies
    except Exception as e:
        logger.warning(f'Geonode HTML scrape ошибка: {e}')

    # Source 3: TheSpeedX/PROXY-List (GitHub raw) — SOCKS5 + HTTP
    for url, proto, label in (
        ("https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/socks5.txt", "socks5", "TheSpeedX SOCKS5"),
        ("https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/http.txt", "http", "TheSpeedX HTTP"),
    ):
        try:
            resp = requests.get(url, timeout=10)
            if resp.status_code == 200:
                added = _append_scraped_lines(proxies, resp.text, proto)
                logger.info(f'{label}: {added} адресов')
        except Exception as e:
            logger.warning(f'{label} scrape ошибка: {e}')

    # Source 4: ProxyScrape v3 API (HTTP)
    try:
        resp = requests.get(
            "https://api.proxyscrape.com/v3/free-proxy-list/get"
            "?request=displayproxies&protocol=http&timeout=10000&country=ru,ua,by,kz,de,fr,pl,nl,gb&anonymity=all&simplified=true",
            timeout=10
        )
        if resp.status_code == 200:
            added = _append_scraped_lines(proxies, resp.text, "http")
            logger.info(f'ProxyScrape v3 HTTP: {added} адресов')
    except Exception as e:
        logger.warning(f'ProxyScrape v3 ошибка: {e}')

    # Source 5: monosans/proxy-list (GitHub raw) — SOCKS5 + HTTP
    for url, proto, label in (
        ("https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/socks5.txt", "socks5", "monosans SOCKS5"),
        ("https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/http.txt", "http", "monosans HTTP"),
    ):
        try:
            resp = requests.get(url, timeout=10)
            if resp.status_code == 200:
                added = _append_scraped_lines(proxies, resp.text, proto)
                logger.info(f'{label}: {added} адресов')
        except Exception as e:
            logger.warning(f'{label} scrape ошибка: {e}')

    return list(set(proxies))


def scrape_github_lists() -> List[str]:
    """
    Scrape SOCKS5 + HTTP/HTTPS addresses from GitHub-hosted public lists.
    Sources: monosans, TheSpeedX, ProxyScrape v4, jetkai, ShiftyTR.
    """
    proxies = []

    sources = [
        (
            "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/socks5.txt",
            "socks5", "monosans SOCKS5"
        ),
        (
            "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/http.txt",
            "http", "monosans HTTP"
        ),
        (
            "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/socks5.txt",
            "socks5", "TheSpeedX SOCKS5"
        ),
        (
            "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/http.txt",
            "http", "TheSpeedX HTTP"
        ),
        (
            "https://api.proxyscrape.com/v4/free-proxy-list/get"
            "?request=display_proxies&protocol=socks5&proxy_format=ipport&format=txt&country=ru,ua,by,kz,de,fr,pl,nl,gb",
            "socks5", "ProxyScrape v4 SOCKS5"
        ),
        (
            "https://api.proxyscrape.com/v4/free-proxy-list/get"
            "?request=display_proxies&protocol=http&proxy_format=ipport&format=txt&country=ru,ua,by,kz,de,fr,pl,nl,gb",
            "http", "ProxyScrape v4 HTTP"
        ),
        (
            "https://raw.githubusercontent.com/jetkai/proxy-list/main/online-proxies/txt/proxies-socks5.txt",
            "socks5", "jetkai SOCKS5"
        ),
        (
            "https://raw.githubusercontent.com/jetkai/proxy-list/main/online-proxies/txt/proxies-http.txt",
            "http", "jetkai HTTP"
        ),
        (
            "https://raw.githubusercontent.com/ShiftyTR/Proxy-List/master/socks5.txt",
            "socks5", "ShiftyTR SOCKS5"
        ),
    ]

    for url, proto, label in sources:
        try:
            resp = requests.get(url, timeout=15)
            if resp.status_code == 200:
                added = _append_scraped_lines(proxies, resp.text, proto)
                logger.info(f'{label}: {added} адресов')
        except Exception as e:
            logger.warning(f'{label} scrape ошибка: {e}')

    return list(dict.fromkeys(proxies))


def scrape_gologin_proxies() -> List[str]:
    """
    Scrape free HTTP/HTTPS/SOCKS5 proxies from gologin.com (geoxy.io API).
    Returns list of proxy strings.
    """
    proxies = []
    api_key = (getattr(config, "GOLOGIN_API_KEY", "") or "").strip()
    if not api_key:
        logger.info('GOLOGIN_API_KEY не задан, источник GoLogin пропущен')
        return proxies
    try:
        url = "https://geoxy.io/proxies?count=99999"
        headers = {
            "Authorization": api_key,
            "Content-Type": "application/json"
        }
        resp = requests.get(url, headers=headers, timeout=15)
        if resp.status_code == 200:
            data = resp.json()
            for item in data:
                address = item.get("address", "")
                protocols = [
                    str(p).lower()
                    for p in item.get("protocols", [])
                    if str(p).lower() in ("http", "https", "socks5")
                ]
                if address and protocols:
                    host_part = str(address).split(':', 1)[0].strip()
                    if not _is_private_or_reserved(host_part):
                        pref = "socks5" if "socks5" in protocols else protocols[0]
                        proxies.append(f"{pref}://{address}")
            logger.info(f'GoLogin API: {len(proxies)} адресов найдено')
    except Exception as e:
        logger.warning(f'GoLogin API scrape ошибка: {e}')

    unique_proxies = list(set(proxies))
    if len(unique_proxies) > 200:
        random.shuffle(unique_proxies)
        unique_proxies = unique_proxies[:200]
    return unique_proxies


def get_proxy_formats_help() -> str:
    return (
        "📋 **Форматы прокси (HTTP / HTTPS / SOCKS5, каждый с новой строки):**\n\n"
        "`socks5://user:pass@ip:port`\n"
        "`http://user:pass@ip:port`\n"
        "`https://user:pass@ip:port`\n"
        "`ip:port`\n"
        "`user:pass@ip:port`\n"
        "`ip:port:user:pass`\n\n"
        "Или нажми кнопку «🌍 Спарсить бесплатные» — "
        "бот сам найдет рабочие SOCKS5 и HTTP/HTTPS прокси из открытых источников."
    )


@bounded_proxy_search
def resolve_and_verify_proxy(requested_proxy: str = "", force_check: bool = True,
                             claim_for_vote: bool = False,
                             save_to_pool: bool = True,
                             force_refresh: bool = False) -> Optional[str]:
    """
    Resolve a working HTTP/HTTPS proxy for an action.
    Tries the requested_proxy first (if provided).
    If it fails or is not provided, falls back to other working addresses from the pool.
    """
    if not config.USE_PROXY:
        return ""

    # Для дневной блокировки нужен свежий фактический внешний IP.
    if claim_for_vote:
        force_check = True

    resolved_proxy = requested_proxy.strip() if requested_proxy else ""
    tried_proxies = set()
    refreshed_pool = False

    def _replenish_pool():
        from services.proxy_pool import prepare_proxy_pool
        budget_obj = current_budget()
        required = 10 if claim_for_vote else 5
        target_override = 15 if claim_for_vote else 8
        cancelled_fn = budget_obj.cancelled if budget_obj else None
        if budget_obj is not None:
            with budget_obj.pause():
                prepare_proxy_pool(
                    required,
                    cancelled=cancelled_fn,
                    target_override=target_override,
                    timeout_override=35,
                    force_refresh=force_refresh,
                )
            budget_obj.ensure_tail(min_checks=4, min_seconds=15.0)
        else:
            prepare_proxy_pool(
                required,
                target_override=target_override,
                timeout_override=35,
                force_refresh=force_refresh,
            )

    for attempt in range(8):
        if not resolved_proxy:
            if attempt >= 4 and not refreshed_pool:
                refreshed_pool = True
                logger.info('Подряд 4 прокси из пула не ответили; обновляем пул в параллели...')
                try:
                    _replenish_pool()
                except Exception as prep_err:
                    logger.warning(f'Не удалось обновить пул прокси: {prep_err}')
            resolved_proxy = (
                get_working_proxy_for_vote()
                if claim_for_vote
                else get_working_proxy_for_check()
            )
            if not resolved_proxy and not refreshed_pool:
                refreshed_pool = True
                logger.info('Пул готовых прокси пуст; запускаем пополнение пула...')
                try:
                    _replenish_pool()
                    resolved_proxy = (
                        get_working_proxy_for_vote()
                        if claim_for_vote
                        else get_working_proxy_for_check()
                    )
                except Exception as prep_err:
                    logger.warning(f'Не удалось пополнить пул прокси: {prep_err}')
            if not resolved_proxy:
                logger.error('Нет доступных HTTP/HTTPS прокси в пуле')
                return None
        if resolved_proxy in tried_proxies:
            logger.warning('Все доступные прокси в пуле исчерпаны при проверке')
            release_proxy(resolved_proxy)
            return None
        tried_proxies.add(resolved_proxy)

        logger.info(f'Проверка прокси, попытка {attempt + 1}: {redact_proxy(resolved_proxy)}')

        if force_check:
            is_personal = bool(requested_proxy and resolved_proxy == requested_proxy.strip())
            try:
                is_ok, ms, proxy_ip, _proto = check_proxy(
                    resolved_proxy,
                    timeout=6,
                    save_to_pool=save_to_pool and not is_personal,
                    update_db=not is_personal,
                    verify_mmotop=bool(getattr(config, "PROXY_VERIFY_MMOTOP", True)),
                    max_latency_ms=int(getattr(config, "PROXY_MAX_LATENCY_MS", 5500)),
                )
            except ProxyBudgetExceeded:
                release_proxy(resolved_proxy)
                raise
            if is_ok:
                logger.info(f'✅ Прокси работает: {proxy_ip} ({ms}ms)')
                try:
                    record_proxy_exit_ip(resolved_proxy, proxy_ip)
                    if claim_for_vote:
                        claimed = reserve_proxy_exit_ip(resolved_proxy, proxy_ip)
                        if not claimed:
                            logger.warning(
                                f'Внешний IP {proxy_ip} уже использовался за последние 24 часа; выбираю другой прокси'
                            )
                            release_proxy(resolved_proxy)
                            resolved_proxy = None
                            continue
                    else:
                        reserve_proxy(resolved_proxy, minutes=15)
                except Exception as ex:
                    logger.warning(f'Не удалось сохранить/зарезервировать внешний IP прокси: {ex}')
                    try:
                        release_proxy(resolved_proxy)
                    except Exception:
                        pass
                    resolved_proxy = None
                    continue
                return resolved_proxy
            else:
                logger.warning(f'Прокси не прошёл проверку: {redact_proxy(resolved_proxy)}')
                try:
                    from db.models import get_db
                    conn = get_db()
                    row = conn.execute("SELECT id FROM proxies WHERE proxy=?", (resolved_proxy,)).fetchone()
                    if row:
                        update_proxy_status(row["id"], "failed")
                except Exception as ex:
                    logger.warning(f'Не удалось пометить прокси как failed в БД: {ex}')
                resolved_proxy = None
        else:
            parsed = parse_proxy(resolved_proxy)
            if not parsed:
                resolved_proxy = None
                continue
            resolved_proxy = parsed['str']
            try:
                reserve_proxy(resolved_proxy, minutes=15)
            except Exception as ex:
                logger.warning(f'Не удалось зарезервировать прокси: {ex}')
            return resolved_proxy

    return None
