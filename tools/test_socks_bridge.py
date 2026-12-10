"""Проверка локального SOCKS5 -> HTTP шлюза (Socks5HttpBridge) вне Chromium."""
import argparse
import sqlite3
import sys
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config
from utils.proxy import parse_proxy
from utils.socks_bridge import Socks5HttpBridge


def _load_candidates_from_db(limit: int = 3) -> list[str]:
    try:
        conn = sqlite3.connect(config.DATABASE)
        rows = conn.execute(
            "SELECT proxy FROM proxies WHERE type='socks5' "
            "ORDER BY CASE status WHEN 'working' THEN 0 WHEN 'untested' THEN 1 ELSE 2 END, score DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [r[0] for r in rows if r and r[0]]
    except Exception:
        return []


def test_bridge_with_proxy(proxy_url: str, timeout: float = 8.0) -> bool:
    parsed = parse_proxy(proxy_url)
    if not parsed or parsed["type"] != "socks5":
        print(f"Некорректный или не-SOCKS5 прокси: {proxy_url}", flush=True)
        return False

    bridge = Socks5HttpBridge(
        socks_host=parsed["host"],
        socks_port=parsed["port"],
        username=parsed.get("user", ""),
        password=parsed.get("pass_", ""),
        connect_timeout=min(timeout, 8.0),
    ).start()
    print(f"Testing {proxy_url} via local_url: {bridge.local_url}", flush=True)
    https_ok = False
    try:
        r = requests.get(
            "https://api.ipify.org",
            proxies={"http": bridge.local_url, "https": bridge.local_url},
            timeout=timeout,
        )
        print("HTTPS OK:", r.status_code, r.text.strip(), flush=True)
        https_ok = r.status_code == 200 and bool(r.text.strip())
    except Exception as e:
        print("HTTPS FAIL:", e, flush=True)

    if https_ok:
        try:
            r2 = requests.get(
                "http://example.com",
                proxies={"http": bridge.local_url},
                timeout=timeout,
            )
            print("HTTP OK:", r2.status_code, flush=True)
        except Exception as e:
            print("HTTP FAIL:", e, flush=True)

    bridge.stop()
    return https_ok


def main() -> int:
    parser = argparse.ArgumentParser(description="Тест Socks5HttpBridge без Chromium")
    parser.add_argument("--proxy", help="SOCKS5 прокси (socks5://[user:pass@]host:port)")
    parser.add_argument("--limit", type=int, default=3, help="Сколько SOCKS5 из БД проверять")
    args = parser.parse_args()

    candidates = [args.proxy] if args.proxy else _load_candidates_from_db(limit=args.limit)
    if not candidates:
        print("Не передан --proxy и в БД нет SOCKS5-кандидатов.", flush=True)
        return 1

    for cand in candidates:
        if test_bridge_with_proxy(cand):
            return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
