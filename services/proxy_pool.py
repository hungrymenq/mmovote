"""Проверка кандидатов до голосования и подготовка запаса разных внешних IP."""
from concurrent.futures import ThreadPoolExecutor
import logging
import threading
import config
from utils.proxy_budget import ProxyBudget, ProxyBudgetExceeded, proxy_budget_scope
import time
import json
from datetime import datetime, timedelta

logger = logging.getLogger('mmovote.proxy_pool')
AUTO_PROXY_STORAGE_LIMIT = 5000
_pool_prepare_lock = threading.Lock()


def safe_group_count(max_age_minutes=None):
    from db.models import get_db, get_now
    from datetime import timedelta
    now_iso = get_now().isoformat()
    cutoff = (get_now() - timedelta(hours=config.PROXY_IP_COOLDOWN_HOURS)).isoformat()
    group = "CASE WHEN p.exit_subnet<>'' THEN p.exit_subnet ELSE p.exit_ip END" if config.PROXY_STRICT_SUBNET_24 else 'p.exit_ip'
    fresh_since = (get_now()-timedelta(minutes=max_age_minutes)).isoformat() if max_age_minutes else ''
    return get_db().execute(f"""
        SELECT COUNT(DISTINCT {group}) FROM proxies p
        WHERE p.status='working' AND p.type IN ('http','https','socks5') AND p.exit_ip<>''
          AND (?='' OR p.last_checked>=?)
          AND (p.reserved_until IS NULL OR datetime(p.reserved_until)<datetime(?))
          AND (p.last_used IS NULL OR datetime(p.last_used)<datetime(?))
          AND p.proxy NOT IN (
              SELECT proxy FROM accounts
              WHERE proxy IS NOT NULL AND proxy != '' AND deleted_at IS NULL AND status != 'deleted'
          )
          AND NOT EXISTS (SELECT 1 FROM proxy_ip_usage u WHERE u.used_at>=?
            AND (u.exit_ip=p.exit_ip OR (?=1 AND p.exit_subnet<>'' AND u.exit_subnet=p.exit_subnet)))
          AND NOT EXISTS (SELECT 1 FROM proxy_ip_reservations r WHERE r.expires_at>?
            AND (r.exit_ip=p.exit_ip OR (?=1 AND r.exit_subnet=p.exit_subnet)))
    """, (fresh_since, fresh_since, now_iso, cutoff, cutoff, int(config.PROXY_STRICT_SUBNET_24),
           now_iso, int(config.PROXY_STRICT_SUBNET_24))).fetchone()[0]


def prepare_proxy_pool(required, *, cancelled=None, target_override=None, timeout_override=None, force_refresh=False):
    from db.models import close_db, get_db, get_now, update_proxy_status, record_proxy_exit_ip, get_setting, set_setting
    from utils.proxy import check_proxy, scrape_github_lists, scrape_geonode_proxies, parse_proxy

    def stopped():
        return bool(cancelled and cancelled())

    with _pool_prepare_lock:
        conn = get_db()
        target = target_override if target_override is not None else max(required + 3, config.PROXY_POOL_TARGET)
        limit = config.PROXY_PREPARE_LIMIT
        seconds = timeout_override if timeout_override is not None else config.PROXY_PREPARE_TIMEOUT
        budget = ProxyBudget(checks=limit, seconds=seconds, cancelled=stopped)
        checked = 0
        # Уже рабочие адреса всё равно повторно проверит движок перед браузером.
        safe = safe_group_count(config.PROXY_READY_MAX_AGE_MINUTES)
        if safe >= target:
            set_setting('proxy_pool_snapshot', json.dumps({'checked': 0, 'safe': safe,
                        'target': target, 'at': get_now().isoformat()}))
            return {'checked': 0, 'safe': safe, 'target': target}

        last_refresh = get_setting('last_proxy_sources_refresh')
        try:
            since_refresh = get_now() - datetime.fromisoformat(last_refresh) if last_refresh else timedelta(days=1)
            refresh_due = since_refresh >= timedelta(minutes=1 if force_refresh else 15)
        except ValueError:
            since_refresh = timedelta(days=1)
            refresh_due = True
        untested_count = conn.execute("SELECT COUNT(*) FROM proxies WHERE status='untested'").fetchone()[0]
        if untested_count == 0 and safe < min(target, 5) and since_refresh >= timedelta(minutes=1 if force_refresh else 2):
            refresh_due = True

        if refresh_due:
            def fetch(source):
                if stopped():
                    return []
                try:
                    return source() or []
                except Exception:
                    logger.exception('Источник прокси временно недоступен')
                    return []
            with ThreadPoolExecutor(max_workers=2) as pool:
                groups = list(pool.map(fetch, [scrape_github_lists, scrape_geonode_proxies]))
            fresh = []
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                stored_count = conn.execute("SELECT COUNT(*) FROM proxies").fetchone()[0]
                if stored_count >= AUTO_PROXY_STORAGE_LIMIT:
                    # Удаляем старые многократно не ответившие адреса, чтобы пул не застревал на 5000 трупах.
                    conn.execute(
                        "DELETE FROM proxies WHERE id IN ("
                        "SELECT id FROM proxies WHERE status='failed' AND fail_count>=3 "
                        "AND proxy NOT IN (SELECT proxy FROM accounts WHERE proxy IS NOT NULL AND proxy!='') "
                        "ORDER BY fail_count DESC, COALESCE(last_checked,'') ASC, id ASC LIMIT 2500)"
                    )
                available = AUTO_PROXY_STORAGE_LIMIT - conn.execute("SELECT COUNT(*) FROM proxies").fetchone()[0]
                for value in (value for group in groups for value in group):
                    if available <= 0:
                        break
                    parsed = parse_proxy(value)
                    if parsed:
                        fresh.append(parsed['str'])
                        inserted = conn.execute("INSERT OR IGNORE INTO proxies(proxy,type,status) VALUES (?,?,'untested')",
                                                (parsed['str'], parsed['type']))
                        available -= inserted.rowcount
            if fresh:
                conn.execute('CREATE TEMP TABLE IF NOT EXISTS fresh_proxy_candidates(proxy TEXT PRIMARY KEY,priority INTEGER)')
                conn.execute('DELETE FROM fresh_proxy_candidates')
                conn.executemany('INSERT OR IGNORE INTO fresh_proxy_candidates VALUES (?,?)', [(p, i) for i, p in enumerate(fresh)])
                conn.commit()
                set_setting('last_proxy_sources_refresh', get_now().isoformat())
        conn.execute('CREATE TEMP TABLE IF NOT EXISTS fresh_proxy_candidates(proxy TEXT PRIMARY KEY,priority INTEGER)')
        seen_ids = set()
        while not stopped() and checked < limit and safe < target and time.monotonic() < budget.deadline:
            now_iso = get_now().isoformat()
            fresh_since = (get_now() - timedelta(minutes=config.PROXY_READY_MAX_AGE_MINUTES)).isoformat()
            candidates = conn.execute("""
                SELECT id,proxy FROM proxies WHERE (status IN ('untested','failed')
                  OR (status='working' AND (last_checked IS NULL OR last_checked<?)))
                  AND type IN ('http','https','socks5')
                  AND (status='working' OR next_check_at IS NULL OR next_check_at<=?)
                  AND (reserved_until IS NULL OR datetime(reserved_until)<=datetime(?))
                  AND proxy NOT IN (
                      SELECT proxy FROM accounts
                      WHERE proxy IS NOT NULL AND proxy != '' AND deleted_at IS NULL AND status != 'deleted'
                  )
                ORDER BY CASE WHEN status='working' THEN 0 WHEN proxy IN (SELECT proxy FROM fresh_proxy_candidates) THEN 1 WHEN status='untested' THEN 2 ELSE 3 END,
                         CASE WHEN proxy IN (SELECT proxy FROM fresh_proxy_candidates) THEN 0 ELSE 1 END,
                         COALESCE((SELECT priority FROM fresh_proxy_candidates f WHERE f.proxy=proxies.proxy),999999),
                         score DESC,COALESCE(next_check_at,''),id DESC LIMIT 3000
            """, (fresh_since, now_iso, now_iso)).fetchall()
            candidates = [r for r in candidates if r['id'] not in seen_ids]
            if not candidates and safe < target:
                stale_delta = timedelta(seconds=30) if force_refresh else timedelta(minutes=5)
                retry_stale_before = (get_now() - stale_delta).isoformat()
                candidates = conn.execute("""
                    SELECT id,proxy FROM proxies
                    WHERE status='failed'
                      AND type IN ('http','https','socks5')
                      AND (last_checked IS NULL OR last_checked<?)
                      AND (reserved_until IS NULL OR datetime(reserved_until)<=datetime(?))
                      AND proxy NOT IN (
                          SELECT proxy FROM accounts
                          WHERE proxy IS NOT NULL AND proxy != '' AND deleted_at IS NULL AND status != 'deleted'
                      )
                    ORDER BY CASE WHEN proxy IN (SELECT proxy FROM fresh_proxy_candidates) THEN 0 ELSE 1 END,
                             fail_count ASC, COALESCE(last_checked,'') ASC, id DESC LIMIT 200
                """, (retry_stale_before, now_iso)).fetchall()
                candidates = [r for r in candidates if r['id'] not in seen_ids]
            from collections import OrderedDict
            groups = OrderedDict()
            for row in candidates:
                parsed = parse_proxy(row['proxy'])
                key = parsed['host'] if parsed else row['proxy']
                groups.setdefault(key, []).append(row)
            batch = []
            while groups and len(batch) < min(20, limit - checked):
                for key in list(groups):
                    batch.append(groups[key].pop(0))
                    if not groups[key]:
                        del groups[key]
                    if len(batch) >= min(20, limit - checked):
                        break
            if not batch:
                break
            for row in batch:
                seen_ids.add(row['id'])

            def check(row):
                if stopped() or time.monotonic() >= budget.deadline:
                    return dict(row), None
                with proxy_budget_scope(budget):
                    try:
                        return dict(row), check_proxy(
                            row['proxy'],
                            timeout=5,
                            update_db=False,
                            verify_mmotop=bool(getattr(config, "PROXY_VERIFY_MMOTOP", True)),
                            max_latency_ms=int(getattr(config, "PROXY_MAX_LATENCY_MS", 5500)),
                        )
                    except ProxyBudgetExceeded:
                        return dict(row), None
                    finally:
                        close_db()

            with ThreadPoolExecutor(max_workers=min(20, len(batch))) as pool:
                results = list(pool.map(check, batch))
            completed = 0
            for row, result in results:
                if result is None:
                    continue
                completed += 1
                ok, ms, ip, _proto = result
                update_proxy_status(row['id'], 'working' if ok else 'failed', ms)
                if ok:
                    record_proxy_exit_ip(row['proxy'], ip)
            checked += completed
            safe = safe_group_count(config.PROXY_READY_MAX_AGE_MINUTES)
            if not completed:
                break
        logger.info('Подготовка пула: %s проверок, %s безопасных групп, требуется %s', checked, safe, target)
        set_setting('proxy_pool_snapshot', json.dumps({'checked': checked, 'safe': safe,
                    'target': target, 'at': get_now().isoformat()}))
        return {'checked': checked, 'safe': safe, 'target': target}
