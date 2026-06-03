"""
Proxy management: check, format, rotate, scrape free proxies
"""
import re
import time
import random
import logging
import requests
from typing import Optional, List

import config
from db.models import (
    add_proxy as db_add_proxy,
    get_proxies as db_get_proxies,
    get_working_proxy as db_get_working,
    update_proxy_status,
    delete_proxy,
    get_all_accounts,
    add_log,
)

logger = logging.getLogger("mmovote.proxy")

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
    8118: 'http', 8082: 'http', 80: 'http', 443: 'http',
    1080: 'socks5', 1081: 'socks5', 9050: 'socks5',
    4145: 'socks5', 4153: 'socks5',
    10800: 'socks5', 1025: 'socks5',
}


def _guess_protocol(host: str, port: int) -> str:
    """Guess proxy protocol from port number. Default: http"""
    return PORT_PROTOCOL_HINTS.get(port, 'http')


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
                if '@' in proxy_str:
                    return dict(type='http', host=groups[2], port=int(groups[3]),
                                user=groups[0], pass_=groups[1],
                                str=f"http://{groups[0]}:{groups[1]}@{groups[2]}:{groups[3]}")
                else:
                    return dict(type='http', host=groups[0], port=int(groups[1]),
                                user=groups[2], pass_=groups[3],
                                str=f"http://{groups[2]}:{groups[3]}@{groups[0]}:{groups[1]}")
    return None


def check_proxy(proxy_str: str, timeout: int = 10) -> tuple:
    """
    Test if proxy works using multiple test URLs (fallback chain).
    Tries the stored protocol first, then falls back to HTTP → SOCKS5 → SOCKS4.

    Returns: (is_working: bool, response_time_ms: int, ip: str, protocol: str)
    """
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
            try:
                start = time.time()
                resp = requests.get(test_url, proxies=proxies, timeout=timeout)
                elapsed = int((time.time() - start) * 1000)
                if resp.status_code == 200:
                    ip = resp.text.strip()[:40]
                    logger.debug(f"Proxy works generally via {proto}: {ip} ({elapsed}ms)")
                    
                    # Target website specific latency check
                    try:
                        mmotop_url = f"{config.MMOTOP_URL}/"
                        headers = {
                            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
                        }
                        mmotop_start = time.time()
                        mmotop_resp = requests.get(mmotop_url, headers=headers, proxies=proxies, timeout=8)
                        
                        # Accept 200, 301, 302, or 403 (Cloudflare challenge) as confirmation that the proxy successfully reached the website
                        if mmotop_resp.status_code in (200, 301, 302, 403):
                            mmotop_elapsed = int((time.time() - mmotop_start) * 1000)
                            logger.debug(f"Proxy successfully connected to MMOTOP via {proto} with target latency {mmotop_elapsed}ms")
                            return True, mmotop_elapsed, ip, proto
                    except Exception as mmotop_err:
                        logger.warning(f"Proxy {test_str[:30]} works generally, but failed to reach MMOTOP: {mmotop_err}")
                        continue
            except Exception:
                continue

    return False, 0, "", ""


def check_proxy_http_bin(proxy_str: str, timeout: int = 10) -> tuple:
    """Simple proxy check using httpbin"""
    return check_proxy(proxy_str, timeout)


def import_proxies_from_text(text: str) -> tuple:
    """Import proxies from multiline text. Returns (added, failed)"""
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


def get_working_proxy_for_vote() -> Optional[str]:
    """Get a verified working proxy, or try to find one"""
    from db.models import get_db
    from datetime import datetime, timedelta
    conn = get_db()

    # 1. Clean up old failed proxies (older than 24 hours) to prevent database bloat
    try:
        one_day_ago = (datetime.now() - timedelta(days=1)).isoformat()
        conn.execute("DELETE FROM proxies WHERE status='failed' AND last_checked < ?", (one_day_ago,))
        conn.commit()
    except Exception as e:
        logger.warning(f"Error cleaning up old failed proxies: {e}")

    # 2. Check if the active proxy pool is running low (< 10 working or untested proxies)
    try:
        active_count = conn.execute("SELECT COUNT(*) FROM proxies WHERE status IN ('untested', 'working')").fetchone()[0]
        if active_count < 10:
            logger.info(f"Active proxy count ({active_count}) is low! Automatically scraping new ones...")
            scraped = scrape_geonode_proxies() + scrape_gologin_proxies()
            if scraped:
                added = 0
                for p_str in scraped:
                    parsed = parse_proxy(p_str)
                    if parsed:
                        try:
                            conn.execute(
                                "INSERT OR IGNORE INTO proxies (proxy, type, status) VALUES (?, ?, ?)",
                                (parsed['str'], parsed['type'], 'untested')
                            )
                            added += 1
                        except Exception:
                            pass
                conn.commit()
                logger.info(f"Auto-scrape completed: added {added} new proxies.")
    except Exception as e:
        logger.warning(f"Error during auto-scraping: {e}")

    # First, try existing working proxies (strict 24h cooldown)
    proxy = db_get_working(strict_24h=True)
    if proxy:
        return proxy

    # Try checking untested proxies in parallel (thread-safe, network-only)
    proxies = db_get_proxies(status="untested")
    if proxies:
        from concurrent.futures import ThreadPoolExecutor, as_completed
        
        chunk_size = 20
        for i in range(0, min(len(proxies), 100), chunk_size):
            chunk = proxies[i:i+chunk_size]
            logger.info(f"Checking {len(chunk)} untested proxies in parallel...")
            
            def test_one(p_item):
                is_ok, ms, ip, proto = check_proxy(p_item["proxy"], timeout=8)
                return p_item, is_ok, ms, ip, proto
 
            working_found = None
            with ThreadPoolExecutor(max_workers=chunk_size) as executor:
                futures = {executor.submit(test_one, p): p for p in chunk}
                for future in as_completed(futures):
                    p_item, is_ok, ms, ip, proto = future.result()
                    if is_ok and not working_found:
                        working_found = (p_item, ms, ip, proto)
                    else:
                        update_proxy_status(p_item["id"], "failed")
            
            if working_found:
                p_item, ms, ip, proto = working_found
                # Protocol correction
                if proto and proto not in p_item["proxy"]:
                    from db.models import get_db
                    conn = get_db()
                    parsed = parse_proxy(p_item["proxy"])
                    if parsed and parsed['type'] != proto:
                        if parsed['user']:
                            new_str = f"{proto}://{parsed['user']}:{parsed['pass_']}@{parsed['host']}:{parsed['port']}"
                        else:
                            new_str = f"{proto}://{parsed['host']}:{parsed['port']}"
                        conn.execute("UPDATE proxies SET proxy=?, type=? WHERE id=?", (new_str, proto, p_item["id"]))
                        conn.commit()
                        p_item["proxy"] = new_str
                
                update_proxy_status(p_item["id"], "working", ms)
                logger.info(f"Found working proxy in parallel check: {p_item['proxy']} ({ms}ms)")
                return p_item["proxy"]

    # Try failed ones again (maybe temporary)
    proxies = db_get_proxies(status="failed")
    if proxies:
        from concurrent.futures import ThreadPoolExecutor, as_completed
        chunk = proxies[:15]
        logger.info(f"Re-checking {len(chunk)} failed proxies in parallel...")
        
        def test_one(p_item):
            is_ok, ms, ip, proto = check_proxy(p_item["proxy"], timeout=8)
            return p_item, is_ok, ms, ip, proto

        working_found = None
        with ThreadPoolExecutor(max_workers=len(chunk)) as executor:
            futures = {executor.submit(test_one, p): p for p in chunk}
            for future in as_completed(futures):
                p_item, is_ok, ms, ip, proto = future.result()
                if is_ok and not working_found:
                    working_found = (p_item, ms, ip, proto)
                else:
                    update_proxy_status(p_item["id"], "failed")
        
        if working_found:
            p_item, ms, ip, proto = working_found
            update_proxy_status(p_item["id"], "working", ms)
            logger.info(f"Found working proxy in failed re-checks: {p_item['proxy']} ({ms}ms)")
            return p_item["proxy"]

    # Last resort fallback: reuse least recently used working proxy
    logger.warning("No unused proxies in the last 24 hours! Reusing least recently used proxy.")
    return db_get_working(strict_24h=False)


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
    Scrape free proxies from geonode.com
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
                logger.info(f"Geonode API: {len(proxies)} proxies")
                return proxies
    except Exception as e:
        logger.warning(f"Geonode API error: {e}")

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
            logger.info(f"Geonode HTML: {len(proxies)} proxies")
            return proxies
    except Exception as e:
        logger.warning(f"Geonode HTML scrape error: {e}")

    # Source 3: TheSpeedX/PROXY-List (GitHub raw)
    try:
        resp = requests.get(
            "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/http.txt",
            timeout=10
        )
        if resp.status_code == 200:
            for line in resp.text.strip().split('\n'):
                line = line.strip()
                if line and ':' in line:
                    proxies.append(f"http://{line}")
    except Exception as e:
        logger.warning(f"TheSpeedX scrape error: {e}")

    # Source 4: proxyscrape.com
    try:
        resp = requests.get(
            "https://api.proxyscrape.com/v2/?request=displayproxies"
            "&protocol=http&timeout=10000&country=all&ssl=all&anonymity=all",
            timeout=10
        )
        if resp.status_code == 200:
            for line in resp.text.strip().split('\n'):
                line = line.strip()
                if line and ':' in line:
                    proxies.append(f"http://{line}")
    except Exception as e:
        logger.warning(f"ProxyScrape error: {e}")

    return list(set(proxies))


def scrape_gologin_proxies() -> List[str]:
    """
    Scrape free proxies from gologin.com (geoxy.io API)
    Returns list of proxy strings
    """
    proxies = []
    try:
        url = "https://geoxy.io/proxies?count=99999"
        headers = {
            "Authorization": "BgPXfhUc8CAhK7wGOqzqz9m77j3sH7",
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
            logger.info(f"GoLogin API: {len(proxies)} proxies found")
    except Exception as e:
        logger.warning(f"GoLogin API scrape error: {e}")
    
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


def resolve_and_verify_proxy(requested_proxy: str = "", force_check: bool = True) -> Optional[str]:
    """
    Resolve a working proxy for an action.
    Tries the requested_proxy first (if provided).
    If it fails or is not provided, falls back to other working proxies from the pool.
    """
    if not config.USE_PROXY:
        return ""

    resolved_proxy = requested_proxy.strip() if requested_proxy else ""
    tried_proxies = set()
    if resolved_proxy:
        tried_proxies.add(resolved_proxy)

    for attempt in range(4):
        if not resolved_proxy or resolved_proxy in tried_proxies:
            resolved_proxy = get_working_proxy_for_vote()
            if not resolved_proxy:
                logger.error("No proxies available in pool")
                return None
            if resolved_proxy in tried_proxies:
                logger.warning("All proxies in pool exhausted during verification")
                break
            tried_proxies.add(resolved_proxy)

        logger.info(f"Verifying proxy (attempt {attempt + 1}): {resolved_proxy[:40]}...")
        
        if force_check:
            is_ok, ms, proxy_ip, _proto = check_proxy(resolved_proxy, timeout=8)
            if is_ok:
                logger.info(f"✅ Proxy OK: {proxy_ip} ({ms}ms)")
                try:
                    from db.models import update_proxy_last_used
                    update_proxy_last_used(resolved_proxy)
                except Exception as ex:
                    logger.warning(f"Failed to update proxy last_used: {ex}")
                return resolved_proxy
            else:
                logger.warning(f"Proxy failed ({resolved_proxy[:40]}), marking as failed in database...")
                try:
                    from db.models import get_db, update_proxy_status
                    conn = get_db()
                    row = conn.execute("SELECT id FROM proxies WHERE proxy=?", (resolved_proxy,)).fetchone()
                    if row:
                        update_proxy_status(row["id"], "failed")
                except Exception as ex:
                    logger.warning(f"Failed to mark proxy as failed in DB: {ex}")
                resolved_proxy = None
        else:
            try:
                from db.models import update_proxy_last_used
                update_proxy_last_used(resolved_proxy)
            except:
                pass
            return resolved_proxy

    return resolved_proxy
