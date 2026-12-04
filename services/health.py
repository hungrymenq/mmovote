"""Показатели результата, отдельно от факта завершения фонового задания."""
from datetime import timedelta


def verification_health(day=None):
    from db.models import get_db, get_now
    conn = get_db()
    day = day or get_now().date().isoformat()
    cutoff = (get_now()-timedelta(hours=6)).isoformat()
    row = conn.execute("""
        SELECT COUNT(DISTINCT CASE WHEN status IN ('submitted','uncertain') AND voted_at<?
                     THEN account_id END) AS overdue,
               COUNT(DISTINCT CASE WHEN check_error<>'' AND status IN ('submitted','uncertain')
                     THEN account_id END) AS errors,
               COUNT(DISTINCT CASE WHEN status='rejected' THEN account_id END) AS rejected
        FROM votes WHERE substr(voted_at,1,10)=?
    """, (cutoff, day)).fetchone()
    confirmed = conn.execute('SELECT COUNT(*) FROM vote_confirmations WHERE vote_day=?', (day,)).fetchone()[0]
    warning = ''
    if row['errors']:
        warning = f"⚠️ Ошибка проверки истории у {row['errors']} аккаунтов. Отправки сохранены; проверка будет повторена."
    if row['overdue'] >= 3 and not confirmed:
        warning = f"🚨 Нет подтверждений: {row['overdue']} аккаунтов ждут более 6 часов. Требуется проверка работы сервиса."
    if row['rejected'] >= 3 and not confirmed:
        warning = f"🚨 Нет подтверждений: у {row['rejected']} аккаунтов голос не найден в истории. Проверьте работу сервиса."
    import json
    snapshot = conn.execute("SELECT value FROM settings WHERE key='proxy_pool_snapshot'").fetchone()
    try:
        pool = json.loads(snapshot[0]) if snapshot else {}
    except (ValueError, TypeError):
        pool = {}
    return dict(overdue=row['overdue'], errors=row['errors'], rejected=row['rejected'],
                confirmed=confirmed, warning=warning, proxy_pool=pool)
