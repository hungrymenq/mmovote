"""Проверка кандидатов до голосования и подготовка запаса разных внешних IP."""
from concurrent.futures import ThreadPoolExecutor
import logging
import config
from utils.proxy_budget import ProxyBudget, ProxyBudgetExceeded, proxy_budget_scope
import time
import json
from datetime import datetime, timedelta

logger = logging.getLogger('mmovote.proxy_pool')
AUTO_PROXY_STORAGE_LIMIT = 5000


def safe_group_count(max_age_minutes=None):
    from db.models import get_db, get_now
    from datetime import timedelta
    cutoff = (get_now() - timedelta(hours=config.PROXY_IP_COOLDOWN_HOURS)).isoformat()
    group = "CASE WHEN p.exit_subnet<>'' THEN p.exit_subnet ELSE p.exit_ip END" if config.PROXY_STRICT_SUBNET_24 else 'p.exit_ip'
    fresh_since = (get_now()-timedelta(minutes=max_age_minutes)).isoformat() if max_age_minutes else ''
    return get_db().execute(f"""
        SELECT COUNT(DISTINCT {group}) FROM proxies p
        WHERE p.status='working' AND p.exit_ip<>''
          AND (?='' OR p.last_checked>=?)
          AND (p.reserved_until IS NULL OR p.reserved_until<?)
          AND (p.last_used IS NULL OR p.last_used<?)
          AND NOT EXISTS (SELECT 1 FROM proxy_ip_usage u WHERE u.used_at>=?
            AND (u.exit_ip=p.exit_ip OR (?=1 AND p.exit_subnet<>'' AND u.exit_subnet=p.exit_subnet)))
          AND NOT EXISTS (SELECT 1 FROM proxy_ip_reservations r WHERE r.expires_at>?
            AND (r.exit_ip=p.exit_ip OR (?=1 AND r.exit_subnet=p.exit_subnet)))
    """, (fresh_since, fresh_since, get_now().isoformat(), cutoff, cutoff, int(config.PROXY_STRICT_SUBNET_24),
           get_now().isoformat(), int(config.PROXY_STRICT_SUBNET_24))).fetchone()[0]


def prepare_proxy_pool(required):
    from db.models import get_db, get_now, update_proxy_status, record_proxy_exit_ip, get_setting, set_setting
    from utils.proxy import check_proxy, scrape_github_lists, scrape_geonode_proxies, parse_proxy

    def stopped():
        return False

    conn = get_db()
    target = max(required + 3, config.PROXY_POOL_TARGET)
    limit = config.PROXY_PREPARE_LIMIT
    budget = ProxyBudget(checks=limit, seconds=config.PROXY_PREPARE_TIMEOUT, cancelled=stopped)
    checked = 0
    # Уже рабочие адреса всё равно повторно проверит движок перед браузером.
    safe = safe_group_count(config.PROXY_READY_MAX_AGE_MINUTES)
    if safe >= target:
        set_setting('proxy_pool_snapshot', json.dumps({'checked': 0, 'safe': safe,
                    'target': target, 'at': get_now().isoformat()}))
        return {'checked': 0, 'safe': safe, 'target': target}
    # Старый остаток untested не должен навсегда перекрывать свежие источники.
    last_refresh = get_setting('last_proxy_sources_refresh')
    try:
        refresh_due = not last_refresh or get_now()-datetime.fromisoformat(last_refresh) >= timedelta(minutes=15)
    except ValueError:
        refresh_due = True
    stored_count = conn.execute("SELECT COUNT(*) FROM proxies").fetchone()[0]
    if refresh_due and stored_count < AUTO_PROXY_STORAGE_LIMIT:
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
            # За время загрузки другой поток мог заполнить пул.
            conn.execute("BEGIN IMMEDIATE")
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
            # Временный список принадлежит соединению; секретов аккаунтов здесь нет.
            conn.execute('CREATE TEMP TABLE IF NOT EXISTS fresh_proxy_candidates(proxy TEXT PRIMARY KEY,priority INTEGER)')
            conn.execute('DELETE FROM fresh_proxy_candidates')
            conn.executemany('INSERT OR IGNORE INTO fresh_proxy_candidates VALUES (?,?)', [(p,i) for i,p in enumerate(fresh)])
            conn.commit()
            set_setting('last_proxy_sources_refresh', get_now().isoformat())
    conn.execute('CREATE TEMP TABLE IF NOT EXISTS fresh_proxy_candidates(proxy TEXT PRIMARY KEY,priority INTEGER)')
    while not stopped() and checked < limit and safe < target and time.monotonic() < budget.deadline:
        fresh_since = (get_now()-timedelta(minutes=config.PROXY_READY_MAX_AGE_MINUTES)).isoformat()
        candidates = conn.execute("""
            SELECT id,proxy FROM proxies WHERE (status IN ('untested','failed')
              OR (status='working' AND (last_checked IS NULL OR last_checked<?)))
              AND (status='working' OR next_check_at IS NULL OR next_check_at<=?)
              AND (reserved_until IS NULL OR reserved_until<=?)
            ORDER BY CASE WHEN status='working' THEN 0 ELSE 1 END,
                     CASE WHEN proxy IN (SELECT proxy FROM fresh_proxy_candidates) THEN 0 ELSE 1 END,
                     CASE WHEN status='untested' THEN 0 ELSE 1 END,
                     COALESCE((SELECT priority FROM fresh_proxy_candidates f WHERE f.proxy=proxies.proxy),999999),
                     COALESCE(next_check_at,''),score DESC,id DESC LIMIT 3000
        """, (fresh_since, get_now().isoformat(), get_now().isoformat())).fetchall()
        # Сотня портов одного узла не должна вытеснять остальные адреса из партии.
        from collections import OrderedDict
        groups = OrderedDict()
        for row in candidates:
            parsed = parse_proxy(row['proxy'])
            key = parsed['host'] if parsed else row['proxy']
            groups.setdefault(key, []).append(row)
        batch = []
        while groups and len(batch) < min(20, limit-checked):
            for key in list(groups):
                batch.append(groups[key].pop(0))
                if not groups[key]:
                    del groups[key]
                if len(batch) >= min(20, limit-checked):
                    break
        if not batch:
            break
        def check(row):
            with proxy_budget_scope(budget):
                try:
                    return dict(row), check_proxy(row['proxy'], timeout=8)
                except ProxyBudgetExceeded:
                    return dict(row), None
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
