"""Проверяемая блокировка одного процесса бота с защитой от повторного PID."""
import json
import os
from pathlib import Path
import psutil

LOCK_PATH = Path(__file__).resolve().parents[1] / '.mmovote.pid'


def task_owner_is_alive(pid, started_at=None):
    """Число PID может быть выдано Windows заново после смерти владельца задачи."""
    if not pid or pid <= 0:
        return False
    try:
        process = psutil.Process(pid)
        if started_at:
            from datetime import datetime, timezone, timedelta
            started = datetime.fromisoformat(started_at)
            if started.tzinfo is None:
                started = started.replace(tzinfo=timezone(timedelta(hours=3)))
            if process.create_time() > started.timestamp()+1:
                return False
        return process.is_running()
    except psutil.AccessDenied:
        return True
    except (psutil.Error, ValueError):
        return False


def vote_lock_owner_is_alive(path):
    """Не путать старый PID в файле с новым процессом, получившим тот же номер."""
    import time
    path = Path(path)
    try:
        modified = path.stat().st_mtime
        content = path.read_text(encoding='utf8').strip()
        if not content.isdigit():
            return time.time()-modified < 5
        process = psutil.Process(int(content))
        return process.create_time() <= modified+1 and process.is_running()
    except FileNotFoundError:
        return False
    except psutil.AccessDenied:
        return True
    except (psutil.Error, ValueError):
        return False
    except OSError:
        # Нельзя удалять чужой живой замок только из-за ошибки чтения.
        return True


def bot_is_running():
    if LOCK_PATH.exists():
        try:
            saved = json.loads(LOCK_PATH.read_text(encoding='utf-8'))
            process = psutil.Process(saved['pid'])
            if abs(process.create_time()-saved['created_at']) < 0.1:
                return True
        except (OSError, ValueError, KeyError, psutil.Error):
            pass
    # Совместимость с ботом, запущенным до введения этого файла.
    root = LOCK_PATH.parent
    # Windows venv использует промежуточный python.exe с теми же аргументами.
    # Он является предком текущего интерпретатора, а не вторым экземпляром бота.
    ignored = {os.getpid()} | {p.pid for p in psutil.Process().parents()}
    for process in psutil.process_iter(['pid', 'name']):
        if process.pid in ignored or 'python' not in (process.info['name'] or '').lower():
            continue
        try:
            for argument in process.cmdline()[1:]:
                if Path(argument).name.lower() == 'main.py':
                    candidate = Path(argument)
                    if not candidate.is_absolute():
                        candidate = Path(process.cwd())/candidate
                    if candidate.resolve().parent == root:
                        return True
        except (OSError, psutil.Error):
            continue
    return False


class BotProcessLock:
    def __enter__(self):
        if bot_is_running():
            raise RuntimeError('MMOVote уже запущен из этой папки')
        try:
            fd = os.open(LOCK_PATH, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            if bot_is_running() or __import__('time').time() - LOCK_PATH.stat().st_mtime < 5:
                raise RuntimeError('Другой процесс уже запускает MMOVote')
            # Предыдущий владелец уже проверен выше, устаревший файл можно убрать.
            LOCK_PATH.unlink()
            fd = os.open(LOCK_PATH, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as output:
            json.dump({'pid': os.getpid(), 'created_at': psutil.Process().create_time()}, output)
        return self

    def __exit__(self, *_args):
        try:
            saved = json.loads(LOCK_PATH.read_text(encoding='utf-8'))
            if saved['pid'] == os.getpid():
                LOCK_PATH.unlink()
        except (OSError, ValueError, KeyError):
            pass
