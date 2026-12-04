"""Общие правила времени отправки и сверки истории по Москве."""
from datetime import datetime, time, timedelta


DAY_END = time(23, 55)
DAY_END_REASON = 'Пауза перед полуночью (23:55–00:00 МСК)'
HISTORY_FIRST_HOURS = 3
HISTORY_RECHECK_HOURS = 3
HISTORY_TECHNICAL_RETRY_MINUTES = 20
HISTORY_SCHEDULER_MINUTES = 15


def window_closed(start_day=None):
    """Мягкая обработка таймингов: принудительное закрытие окна отключено."""
    return False


def next_open_time(when):
    return when


def history_check_time(voted_at, last_checked, check_error):
    due = datetime.fromisoformat(voted_at) + timedelta(hours=HISTORY_FIRST_HOURS)
    if last_checked:
        interval = timedelta(minutes=HISTORY_TECHNICAL_RETRY_MINUTES) if check_error else timedelta(hours=HISTORY_RECHECK_HOURS)
        due = max(due, datetime.fromisoformat(last_checked) + interval)
    return due


def next_history_slot(when):
    rounded = when.replace(second=0, microsecond=0)
    if rounded < when:
        rounded += timedelta(minutes=1)
    rounded += timedelta(minutes=(-rounded.minute) % HISTORY_SCHEDULER_MINUTES)
    return next_open_time(rounded)


def next_vote_slot(when, daily_time):
    """Показать ближайший слот основного запуска или часового повтора."""
    when = next_open_time(when)
    try:
        hour, minute = map(int, daily_time.split(':'))
        daily = time(hour, minute)
    except ValueError:
        daily = time(1, 0)
    next_daily = datetime.combine(when.date(), daily)
    if next_daily < when:
        next_daily += timedelta(days=1)
    hourly = when.replace(minute=0, second=0, microsecond=0)
    if hourly < when:
        hourly += timedelta(hours=1)
    if hourly.hour < 4:
        hourly = hourly.replace(hour=4)
    if daily >= DAY_END:
        return hourly
    return min(hourly, next_daily)
