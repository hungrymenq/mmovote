"""Резервирование SQLite, архив технических событий и напоминания."""
import gzip
import json
import logging
import shutil
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
import config

logger = logging.getLogger('mmovote.maintenance')


def backup_database(destination=None):
    """Согласованная копия, включая WAL. Исходная БД открывается только для чтения."""
    from db.models import get_now
    source_path = Path(config.DATABASE).resolve()
    folder = Path(config.BACKUP_DIR).resolve()
    if destination is None:
        folder.mkdir(parents=True, exist_ok=True)
    target = Path(destination) if destination else folder / f"mmovote_{get_now():%Y%m%d_%H%M%S_%f}.db"
    if target.exists():
        raise ValueError('Резервная копия уже существует; выберите новый путь')
    if target.resolve() == source_path:
        raise ValueError('Резервная копия должна иметь отдельный путь')
    temporary = target.with_suffix('.partial')
    try:
        with closing(sqlite3.connect(source_path.as_uri()+'?mode=ro', uri=True)) as source:
            with closing(sqlite3.connect(temporary)) as copy:
                source.backup(copy, pages=256, sleep=0.02)
                if copy.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                    raise RuntimeError('Резервная копия не прошла проверку SQLite')
        temporary.replace(target)
    finally:
        if temporary.exists():
            temporary.unlink()
    return str(target)


def prune_backups():
    import time
    cutoff = time.time()-config.BACKUP_KEEP_DAYS*86400
    folder = Path(config.BACKUP_DIR).resolve()
    files = sorted(folder.glob('mmovote_*.db'), key=lambda p: p.stat().st_mtime)
    # Даже при неправильной дате оставляем две последние проверенные копии.
    for path in files[:-2]:
        if path.stat().st_mtime < cutoff and path.resolve().parent == folder:
            path.unlink()


def restore_backup(source, destination):
    """Восстановить в новый файл, сохраняя существующую рабочую базу."""
    source = Path(source).resolve()
    destination = Path(destination).resolve()
    if destination.exists() or destination == Path(config.DATABASE).resolve():
        raise ValueError('Выберите новый путь для восстановления, без перезаписи рабочей БД')
    with closing(sqlite3.connect(source.as_uri()+'?mode=ro', uri=True)) as backup:
        if backup.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
            raise RuntimeError('Копия повреждена; восстановление отменено')
        with closing(sqlite3.connect(destination)) as restored:
            backup.backup(restored)
            if restored.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                raise RuntimeError('Восстановленная база не прошла проверку')
    return str(destination)


def archive_technical_audit():
    """Сначала закрыть архив, затем удалить только включённые в него строки."""
    from db.models import get_db, get_now
    conn = get_db()
    # Старый аудит использует SQLite CURRENT_TIMESTAMP, то есть UTC.
    cutoff = (datetime.now(timezone.utc).replace(tzinfo=None)-timedelta(days=config.TECH_LOG_RETENTION_DAYS)).isoformat(sep=' ')
    maximum = conn.execute("SELECT MAX(id) FROM audit_logs WHERE action='proxy_status_updated' AND created_at<?", (cutoff,)).fetchone()[0]
    if maximum is None:
        return 0
    folder = Path(config.BACKUP_DIR).resolve() / 'technical_archives'
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"audit_proxy_{maximum}.jsonl.gz"
    temporary = target.with_suffix('.partial')
    count = 0
    with gzip.open(temporary, 'wt', encoding='utf-8') as archive:
        for row in conn.execute("SELECT * FROM audit_logs WHERE action='proxy_status_updated' AND created_at<? AND id<=? ORDER BY id", (cutoff, maximum)):
            archive.write(json.dumps(dict(row), ensure_ascii=False) + '\n')
            count += 1
    temporary.replace(target)
    while True:
        cursor = conn.execute("DELETE FROM audit_logs WHERE id IN (SELECT id FROM audit_logs WHERE action='proxy_status_updated' AND created_at<? AND id<=? LIMIT 10000)", (cutoff, maximum))
        conn.commit()
        if cursor.rowcount < 10000:
            break
    return count


def run_maintenance():
    from db.models import get_db, get_now, set_setting
    path = backup_database()
    from utils.key_backup import backup_key
    backup_key()
    archived = archive_technical_audit()
    conn = get_db()
    day_cutoff = (get_now()-timedelta(days=30)).date().isoformat()
    conn.execute('DELETE FROM report_messages WHERE report_day<?', (day_cutoff,))
    conn.execute("DELETE FROM settings WHERE key LIKE 'vote_notice:%' AND substr(key,instr(key,':')+1)<>'' AND key NOT LIKE ?",
                 ('vote_notice:%:' + get_now().date().isoformat() + ':%',))
    conn.commit()
    prune_backups()
    set_setting('last_successful_backup', get_now().isoformat())
    free_gb = shutil.disk_usage(Path(config.DATABASE).resolve().parent).free / 1024**3
    logger.info('Резервная копия проверена; архивировано технических записей: %s; свободно %.1f ГБ', archived, free_gb)
    return {'backup': path, 'archived': archived, 'free_gb': free_gb}


async def daily_maintenance(client):
    import asyncio
    from db.models import get_db, get_now, get_setting, set_setting
    from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup
    from pyrogram.enums import ParseMode
    import html
    try:
        result = await asyncio.to_thread(run_maintenance)
        if result['free_gb'] < 2:
            for admin in config.ADMIN_IDS:
                await client.send_message(admin, '⚠️ Свободного места на диске меньше 2 ГБ. Проверьте раздел обслуживания.')
    except Exception:
        logger.exception('Не удалось выполнить ежедневное обслуживание')
        for admin in config.ADMIN_IDS:
            try:
                await client.send_message(admin, '⚠️ Резервная копия не создана. Проверьте журнал обслуживания.')
            except Exception:
                pass
        return
    now = get_now()
    conn = get_db()
    users = conn.execute("SELECT tg_id,subscription_until FROM users WHERE status='active' AND subscription_until>=? AND subscription_until<?",
                         (now.isoformat(), (now+timedelta(days=config.SUBSCRIPTION_REMINDER_DAYS)).isoformat())).fetchall()
    for user in users:
        marker = f"subscription_reminder:{user['tg_id']}:{user['subscription_until']}"
        if get_setting(marker):
            continue
        try:
            await client.send_message(user['tg_id'], '⏳ Ваша подписка скоро закончится. Продлить её можно через администратора.',
                                      reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton('💬 Связаться с администратором', url=config.ADMIN_CONTACT_URL)]]))
            set_setting(marker, '1')
        except Exception:
            logger.exception('Не удалось отправить напоминание о подписке')


def compact_database():
    """Сжимать только при остановленном боте, после проверенной копии."""
    import psutil
    from db.models import get_db
    from utils.process_lock import bot_is_running
    if bot_is_running():
        raise RuntimeError('Сначала остановите бот; сжатие выполняется в отдельном окне обслуживания')
    conn = get_db()
    for row in conn.execute("SELECT owner_pid FROM task_queue WHERE state IN ('running','sending')"):
        if row['owner_pid'] and psutil.pid_exists(row['owner_pid']):
            raise RuntimeError('Сначала остановите выполняющиеся задачи бота')
    backup_database()
    archive_technical_audit()
    conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
    conn.execute('VACUUM')
    if conn.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
        raise RuntimeError('База не прошла проверку после сжатия')


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description='Резервирование и обслуживание MMOVote')
    parser.add_argument('--compact', action='store_true', help='Сжать БД после остановки бота')
    parser.add_argument('--restore', metavar='КОПИЯ', help='Восстановить проверенную копию в новый файл')
    parser.add_argument('--destination', metavar='НОВЫЙ_ФАЙЛ', help='Отдельный путь для восстановленной базы')
    options = parser.parse_args()
    if options.restore:
        if not options.destination or options.compact:
            parser.error('Для восстановления задайте --destination, без --compact')
        print('Копия проверена и восстановлена:', restore_backup(options.restore, options.destination))
        raise SystemExit(0)
    from db.models import init_db
    if options.compact:
        from utils.process_lock import bot_is_running
        if bot_is_running():
            raise SystemExit('Сначала остановите бот перед сжатием базы.')
    init_db(backup_before_migration=True)
    if options.compact:
        compact_database()
        print('База проверена и сжата; резервная копия сохранена.')
    else:
        result = run_maintenance()
        print('Резервная копия проверена. Архивировано технических записей:', result['archived'])
