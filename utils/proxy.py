"""
Proxy management: check, format, rotate, scrape free адресов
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
from utils.proxy_budget import bounded_proxy_search, current_budget, ProxyBudgetExceeded
from db.models import (
    add_proxy as db_add_proxy,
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
    r'^(?:(https?|socks4|socks5)://)?([^:]+):([^@]+)@([^:]+):(\d+)$',
    r'^(https?|socks4|socks5)://([^:]+):(\d+)$',
    r'^([^:]+):(\d+)$',
    r'^([^:]+):([^@]+)@([^:]+):(\d+)$',
    r'^([^:]+):(\d+):([^:]+):([^:]+)$',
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


def _extract_public_ip(response: requests.Response) -> str:
    """Извлечь и проверить внешний IP из текстового или JSON-ответа."""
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

    for candidate in candidates:
        for part in str(candidate).replace(",", " ").split():
            value = part.strip("[]{}\"'")
            try:
                return str(ipaddress.ip_address(value))
            except ValueError:
                continue
    return ""


def parse_proxy(proxy_str: str) -> Optional[dict]:
    """Parse proxy string into components"""
    proxy_str = proxy_str.strip()
    # GoLogin free proxy format check (e.g. "Соединенные Штаты Америки 35ms socks5 elite 64.188.77.221:1080")
    gologin_match = re.search(r'\b(socks5|socks4|http|https)\s+(?:\w+\s+)?(\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}:\d+)\b', proxy_str, re.IGNORECASE)
    if gologin_match:
        proto = gologin_match.group(1).lower()
        addr = gologin_match.group(2)
        proxy_str = f"{proto}://{addr}"

    for pattern in PROXY_PATTERNS:
        m = re.match(pattern, proxy_str)
        if m:
            groups = m.groups()
            proto = groups[0] or 'http'
            if len(groups) == 5:
                proto = groups[0] or _guess_protocol(groups[3], int(groups[4]))
                return dict(type=proto, host=groups[3], port=int(groups[4]),
                            user=groups[1], pass_=groups[2],
                            str=f"{proto}://{groups[1]}:{groups[2]}@{groups[3]}:{groups[4]}")
            elif len(groups) == 3:
                return dict(type=proto, host=groups[1], port=int(groups[2]),
                            user='', pass_='',
                            str=f"{proto}://{groups[1]}:{groups[2]}")
            elif len(groups) == 2:
                proto = _guess_protocol(groups[0], int(groups[1]))
                return dict(type=proto, host=groups[0], port=int(groups[1]),
                            user='', pass_='',
                            str=f"{proto}://{groups[0]}:{groups[1]}")
            elif len(groups) == 4:
                proto = _guess_protocol(groups[2] if '@' in proxy_str else groups[0], int(groups[3] if '@' in proxy_str else groups[1]))
                if '@' in proxy_str:
                    return dict(type=proto, host=groups[2], port=int(groups[3]),
                                user=groups[0], pass_=groups[1],
                                str=f"{proto}://{groups[0]}:{groups[1]}@{groups[2]}:{groups[3]}")
                else:
                    return dict(type=proto, host=groups[0], port=int(groups[1]),
                                user=groups[2], pass_=groups[3],
                                str=f"{proto}://{groups[2]}:{groups[3]}@{groups[0]}:{groups[1]}")
    return None


def check_proxy(proxy_str: str, timeout: int = 10) -> tuple:
    """
    Test if proxy works using multiple test URLs (fallback chain).
    Tries the stored protocol first, then falls back to HTTP → SOCKS5 → SOCKS4.

    Returns: (is_working: bool, response_time_ms: int, ip: str, protocol: str)
    """
    budget = current_budget()
    if budget:
        budget.take()
    parsed = parse_proxy(proxy_str)
    if not parsed:
        return False, 0, "", ""

    base_host = parsed['host']
    base_port = parsed['port']
    base_user = parsed['user']
    base_pass = parsed['pass_']

    # Use only 2 fast endpoints
    test_urls = [
        "https://api.ipify.org",
        "https://httpbin.org/ip",
    ]

    # Only attempt fallback protocols if protocol prefix was not explicitly provided
    if proxy_str.startswith(('http://', 'https://', 'socks4://', 'socks5://')):
        protocols_to_try = [parsed['type']]
    else:
        protocols_to_try = ['http', 'socks5', 'socks4']
        stored_proto = parsed['type']
        if stored_proto in protocols_to_try:
            protocols_to_try.remove(stored_proto)
        protocols_to_try.insert(0, stored_proto)

    for proto in protocols_to_try:
        if base_user:
            test_str = f"{proto}://{base_user}:{base_pass}@{base_host}:{base_port}"
        else:
            test_str = f"{proto}://{base_host}:{base_port}"

        proxies = {"http": test_str, "https": test_str}

        for test_url in test_urls:
            if budget:
                budget.timeout(timeout)
            try:
                start = time.time()
                resp = requests.get(test_url, proxies=proxies, timeout=budget.timeout(timeout) if budget else timeout)
                elapsed = int((time.time() - start) * 1000)
                if resp.status_code == 200:
                    ip = _extract_public_ip(resp)
                    if not ip:
                        logger.debug(f'Сервис проверки прокси не вернул корректный внешний IP: {test_url}')
                        continue
                    logger.debug(f'Прокси работает через {proto}: {ip} ({elapsed}ms)')
                    
                    # Target website specific latency check
                    try:
                        mmotop_url = f"{config.MMOTOP_URL}/"
                        headers = {
                            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
                        }
                        mmotop_start = time.time()
                        mmotop_resp = requests.get(mmotop_url, headers=headers, proxies=proxies, timeout=budget.timeout(8) if budget else 8)
                        
                        # Accept 200, 301, 302, or 403 (Cloudflare challenge) as confirmation that the proxy successfully reached the website
                        if mmotop_resp.status_code in (200, 301, 302, 403):
                            mmotop_elapsed = int((time.time() - mmotop_start) * 1000)
                            logger.debug(f'Proxy successfully connected на MMOTOP via {proto} with target latency {mmotop_elapsed}ms')
                            return True, mmotop_elapsed, ip, proto
                    except Exception as mmotop_err:
                        logger.warning(
                            f'Прокси {redact_proxy(test_str)} доступен, но MMOTOP не открылся: {mmotop_err}'
                        )
                        continue
            except Exception:
                continue

    return False, 0, "", ""


def check_proxy_http_bin(proxy_str: str, timeout: int = 10) -> tuple:
    """Simple proxy check using httpbin"""
    return check_proxy(proxy_str, timeout)


def import_proxies_from_text(text: str) -> tuple:
    """Import адресов from multiline text. Returns (added, failed)"""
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
    from db.models import get_db, get_now
    from concurrent.futures import ThreadPoolExecutor
    from utils.proxy_budget import current_budget, proxy_budget_scope, ProxyBudgetExceeded
    budget = current_budget()
    budget.timeout(8)
    if budget.remaining <= 0:
        raise ProxyBudgetExceeded('Достигнут предел проверок прокси; задача отложена')
    # Не ждём чужой поиск дольше остатка общего времени.
    if not _proxy_search_lock.acquire(timeout=max(0.01, budget.deadline-time.monotonic())):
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
                  AND (next_check_at IS NULL OR next_check_at<=?)
                ORDER BY CASE WHEN status='untested' THEN 0 ELSE 1 END,score DESC,id
                LIMIT ?
            """, (get_now().isoformat(), min(10, budget.remaining-1))).fetchall()
            if not batch:
                break
            def check(row):
                with proxy_budget_scope(budget):
                    try:
                        return row, check_proxy(row['proxy'], timeout=8)
                    except ProxyBudgetExceeded:
                        return row, None
            with ThreadPoolExecutor(max_workers=min(10,len(batch))) as pool:
                checked = list(pool.map(check, batch))
            for row, result in checked:
                if result is None:
                    continue
                ok, ms, ip, protocol = result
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
    # Если рабочих записей ещё нет, штатный поиск проверит и добавит новые.
    return get_working_proxy_for_vote()


def assign_proxy_to_account(account_id: int, proxy_str: str) -> bool:
    """Assign a specific proxy to an account"""
    from db.models import get_db
    conn = get_db()
    try:
        conn.execute("UPDATE accounts SET proxy=? WHERE id=?", (proxy_str, account_id))
        conn.commit()
        add_log(account_id, "proxy_assigned", proxy_str[:50])
        return True
    except:
        return False


def scrape_geonode_proxies() -> List[str]:
    """
    Scrape free адресов from geonode.com
    Returns list of proxy strings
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
            "protocols": "http,https,socks4,socks5",
        }
        resp = requests.get(url, params=params, timeout=10)
        if resp.status_code == 200:
            data = resp.json()
            for item in data.get("data", []):
                ip = item.get("ip", "")
                port = item.get("port", "")
                protocols = item.get("protocols", ["http"])
                if ip and port:
                    proto = protocols[0] if protocols else "http"
                    proxy_str = f"{proto}://{ip}:{port}"
                    proxies.append(proxy_str)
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
            # HTML table rows: <tr><td>ip</td><td>port</td><td>...</td><td>protocol</td></tr>
            ip_port_pattern = re.compile(
                r'<tr[^>]*>.*?<td[^>]*>(\d+\.\d+\.\d+\.\d+)</td>'
                r'.*?<td[^>]*>(\d+)</td>.*?'
                r'<td[^>]*>([^<]+)</td>',  # protocol
                re.DOTALL
            )
            for match in ip_port_pattern.finditer(html):
                ip = match.group(1)
                port = match.group(2)
                proto = match.group(3).strip().lower()
                if proto.startswith("socks5"):
                    proto = "socks5"
                elif proto.startswith("socks4"):
                    proto = "socks4"
                else:
                    proto = "http"
                proxies.append(f"{proto}://{ip}:{port}")

            # Also try JSON data embedded in the page
            json_pattern = re.search(
                r'{"ip":\s*"(\d+\.\d+\.\d+\.\d+)"[^}]*"port":\s*(\d+)[^}]*"protocols":\s*\["([^"]+)"',
                html
            )
            if not proxies and not json_pattern:
                # Try simpler regex: just find ip:port patterns
                simple_pattern = re.findall(
                    r'(\d+\.\d+\.\d+\.\d+):(\d+)',
                    html
                )
                for ip, port in set(simple_pattern):
                    if int(port) in (80, 8080, 3128, 1080, 8888, 9999, 4153):
                        proto = _guess_protocol(ip, int(port))
                        proxies.append(f"{proto}://{ip}:{port}")

        if proxies:
            # Deduplicate
            proxies = list(set(proxies))
            logger.info(f'Geonode HTML: {len(proxies)} адресов')
            return proxies
    except Exception as e:
        logger.warning(f'Geonode HTML scrape ошибка: {e}')

    # Source 3: TheSpeedX/PROXY-List (GitHub raw) — HTTP
    try:
        resp = requests.get(
            "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/http.txt",
            timeout=10
        )
        if resp.status_code == 200:
            count_before = len(proxies)
            for line in resp.text.strip().split('\n'):
                line = line.strip()
                if line and ':' in line and len(line.split(':')) == 2:
                    proxies.append(f"http://{line}")
            logger.info(f'TheSpeedX HTTP: {len(proxies) - count_before} адресов')
    except Exception as e:
        logger.warning(f'TheSpeedX scrape ошибка: {e}')

    # Source 4: ProxyScrape v3 API (HTTP) — updated from v2
    try:
        resp = requests.get(
            "https://api.proxyscrape.com/v3/free-proxy-list/get"
            "?request=displayproxies&protocol=http&timeout=10000&country=ru,ua,by,kz,de,fr,pl,nl,gb&anonymity=all&simplified=true",
            timeout=10
        )
        if resp.status_code == 200:
            count_before = len(proxies)
            for line in resp.text.strip().split('\n'):
                line = line.strip().rstrip('\r')
                if line and ':' in line and len(line.split(':')) == 2:
                    proxies.append(f"http://{line}")
            logger.info(f'ProxyScrape v3 HTTP: {len(proxies) - count_before} адресов')
    except Exception as e:
        logger.warning(f'ProxyScrape v3 ошибка: {e}')

    # Source 5: monosans/proxy-list (GitHub raw) — HTTP
    try:
        resp = requests.get(
            "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/http.txt",
            timeout=10
        )
        if resp.status_code == 200:
            count_before = len(proxies)
            for line in resp.text.strip().split('\n'):
                line = line.strip()
                if line and ':' in line and len(line.split(':')) == 2:
                    proxies.append(f"http://{line}")
            logger.info(f'monosans HTTP: {len(proxies) - count_before} адресов')
    except Exception as e:
        logger.warning(f'monosans HTTP scrape ошибка: {e}')

    return list(set(proxies))


def scrape_github_lists() -> List[str]:
    """
    Scrape SOCKS5 адресов from GitHub-hosted public lists.
    Sources: TheSpeedX, monosans, ProxyScrape v3 SOCKS5.
    Returns list of socks5://ip:port strings.
    """
    proxies = []

    sources = [
        # (url, protocol_prefix, label)
        # monosans: прокси проверяются перед публикацией — самый надёжный
        (
            "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/socks5.txt",
            "socks5", "monosans SOCKS5"
        ),
        (
            "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/http.txt",
            "http", "monosans HTTP"
        ),
        # TheSpeedX: большой объём, обновляется ежедневно
        (
            "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/socks5.txt",
            "socks5", "TheSpeedX SOCKS5"
        ),
        (
            "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/socks4.txt",
            "socks4", "TheSpeedX SOCKS4"
        ),
        # ProxyScrape v4: обновляется каждую минуту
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
        # jetkai: автообновление по расписанию
        (
            "https://raw.githubusercontent.com/jetkai/proxy-list/main/online-proxies/txt/proxies-socks5.txt",
            "socks5", "jetkai SOCKS5"
        ),
        (
            "https://raw.githubusercontent.com/jetkai/proxy-list/main/online-proxies/txt/proxies-http.txt",
            "http", "jetkai HTTP"
        ),
        # ShiftyTR: обновляется каждый час
        (
            "https://raw.githubusercontent.com/ShiftyTR/Proxy-List/master/socks5.txt",
            "socks5", "ShiftyTR SOCKS5"
        ),
    ]

    for url, proto, label in sources:
        try:
            resp = requests.get(url, timeout=12)
            if resp.status_code == 200:
                count_before = len(proxies)
                for line in resp.text.strip().split('\n'):
                    line = line.strip().rstrip('\r')
                    if line and ':' in line and len(line.split(':')) == 2:
                        proxies.append(f"{proto}://{line}")
                logger.info(f'{label}: {len(proxies) - count_before} адресов')
        except Exception as e:
            logger.warning(f'{label} scrape ошибка: {e}')

    return list(dict.fromkeys(proxies))


def scrape_gologin_proxies() -> List[str]:
    """
    Scrape free адресов from gologin.com (geoxy.io API)
    Returns list of proxy strings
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
                protocols = item.get("protocols", [])
                if address and protocols:
                    proto = protocols[0].lower()
                    proxies.append(f"{proto}://{address}")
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
        "📋 **Форматы прокси (каждый с новой строки):**\n\n"
        "`http://user:pass@ip:port`\n"
        "`socks5://user:pass@ip:port`\n"
        "`ip:port`\n"
        "`user:pass@ip:port`\n"
        "`ip:port:user:pass`\n\n"
        "Или нажми кнопку «🌍 Спарсить бесплатные» — "
        "бот сам найдет рабочие прокси из открытых источников."
    )


@bounded_proxy_search
def resolve_and_verify_proxy(requested_proxy: str = "", force_check: bool = True,
                             claim_for_vote: bool = False) -> Optional[str]:
    """
    Resolve a working proxy for an action.
    Tries the requested_proxy first (if provided).
    If it fails or is not provided, falls back to other working адресов from the pool.
    """
    if not config.USE_PROXY:
        return ""

    # Для дневной блокировки нужен свежий фактический внешний IP.
    if claim_for_vote:
        force_check = True

    resolved_proxy = requested_proxy.strip() if requested_proxy else ""
    tried_proxies = set()

    for attempt in range(4):
        if not resolved_proxy:
            resolved_proxy = (
                get_working_proxy_for_vote()
                if claim_for_vote
                else get_working_proxy_for_check()
            )
            if not resolved_proxy:
                logger.error('No адресов available в pool')
                return None
        if resolved_proxy in tried_proxies:
            logger.warning('All адресов в pool exhausted during verification')
            release_proxy(resolved_proxy)
            return None
        tried_proxies.add(resolved_proxy)

        logger.info(f'Проверка прокси, попытка {attempt + 1}: {redact_proxy(resolved_proxy)}')
        
        if force_check:
            try:
                is_ok, ms, proxy_ip, _proto = check_proxy(resolved_proxy, timeout=8)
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
                    from db.models import get_db, update_proxy_status
                    conn = get_db()
                    row = conn.execute("SELECT id FROM proxies WHERE proxy=?", (resolved_proxy,)).fetchone()
                    if row:
                        update_proxy_status(row["id"], "failed")
                except Exception as ex:
                    logger.warning(f'Не удалось mark proxy as failed в DB: {ex}')
                resolved_proxy = None
        else:
            try:
                reserve_proxy(resolved_proxy, minutes=15)
            except Exception as ex:
                logger.warning(f'Не удалось update/reserve proxy: {ex}')
            return resolved_proxy

    return None
