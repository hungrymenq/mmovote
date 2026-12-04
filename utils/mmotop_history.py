"""Безопасный разбор истории голосов MMOTOP без запуска браузера."""

import html as html_module
import re
import hashlib
import ipaddress
from typing import Iterable


def _plain_text(value: str) -> str:
    value = re.sub(r"<[^>]+>", " ", value or "")
    value = html_module.unescape(value)
    return " ".join(value.split()).strip()


def _normalized(value: str) -> str:
    return _plain_text(value).casefold()


class HistoryFormatError(ValueError):
    """Страница не позволяет надёжно проверить наличие голоса."""


def parse_vote_history_rows(page_html: str) -> list[dict]:
    """Читать колонки по заголовкам; неизвестная страница не означает отказ."""
    aliases = {
        'когда засчитан': 'date', 'дата': 'date', 'ip': 'ip', 'ip адрес': 'ip',
        'сервер': 'server', 'имя персонажа': 'nickname', 'ник': 'nickname',
        'тип голоса': 'type', 'количество': 'votes', 'статус': 'status',
    }
    for table in re.findall(r'<table\b[^>]*>(.*?)</table>', page_html or '', re.S | re.I):
        rows = re.findall(r'<tr\b[^>]*>(.*?)</tr>', table, re.S | re.I)
        columns = None
        modern = False
        result = []
        for row_html in rows:
            cells = re.findall(r'<t[dh]\b[^>]*>(.*?)</t[dh]>', row_html, re.S | re.I)
            headings = {aliases[_normalized(cell)]: i for i, cell in enumerate(cells)
                        if _normalized(cell) in aliases}
            if {'date', 'nickname', 'server', 'votes'} <= headings.keys():
                columns, modern = headings, True
                continue
            if {'date', 'nickname', 'ip'} <= headings.keys():
                columns = headings
                continue
            if columns is None:
                # Совместимость со старым форматом разрешена только при настоящем IP.
                if len(cells) < 3:
                    continue
                try:
                    ipaddress.ip_address(_plain_text(cells[1]))
                except ValueError:
                    continue
                columns = dict(date=0, ip=1, nickname=2)
                if len(cells) > 3:
                    columns['votes'] = 3
                if len(cells) > 4:
                    columns['status'] = 4
            if len(cells) <= max(columns.values()):
                if any(word in _normalized(row_html) for word in ('нет голос', 'не найден', 'пока нет')):
                    continue
                raise HistoryFormatError('Изменился состав колонок истории MMOTOP')
            values = {name: _plain_text(cells[i]) for name, i in columns.items()}
            match = re.search(r'\b(\d{2}-\d{2}-\d{4})\b', values['date'])
            if not match or not values.get('nickname'):
                raise HistoryFormatError('Не удалось разобрать дату или персонажа в истории MMOTOP')
            server_cell = cells[columns['server']] if modern else ''
            server_match = re.search(r'/servers/(\d+)(?:[/?#\s\"\x27<]|$)', server_cell, re.I)
            count = values.get('votes', '')
            if modern and not re.fullmatch(r'\d+(?:[.,]\d+)?\s*\*?', count):
                raise HistoryFormatError('Не удалось разобрать количество голосов MMOTOP')
            result.append({
                'date': match.group(1), 'date_text': values['date'],
                'nickname': values['nickname'], 'ip': values.get('ip', ''),
                'votes': count, 'status': values.get('status', ''),
                'server': values.get('server', ''),
                'server_id': server_match.group(1) if server_match else '',
                'type': values.get('type', ''), 'schema': 'mmotop' if modern else 'legacy',
            })
        if columns is not None:
            return result
    raise HistoryFormatError('Страница истории MMOTOP не распознана; отрицательная проверка не засчитана')


def _target_date(voted_at: str) -> str:
    date_part = (voted_at or "").replace("T", " ").split(" ", 1)[0]
    parts = date_part.split("-")
    if len(parts) != 3:
        return ""
    return f"{parts[2]}-{parts[1]}-{parts[0]}"


def history_row_is_accepted(row: dict) -> bool:
    """Явный отказ, ожидание и нулевой результат не подтверждают голос."""
    status = _normalized(row.get('status', ''))
    if any(word in status for word in ('отклон', 'не принят', 'не засчит', 'неактив', 'не подтвержд', 'не учт', 'будет', 'обработк', 'отказ', 'провер', 'ожида', 'rejected', 'pending', 'inactive', 'invalid', 'denied')):
        return False
    count = _plain_text(row.get('votes', '')).rstrip('*').strip()
    if re.fullmatch(r'-?\d+(?:[.,]\d+)?', count) and float(count.replace(',', '.')) <= 0:
        return False
    return not status or any(word in status for word in ('принят', 'засчит', 'учтён', 'учтен', 'учтено', 'успеш', 'подтвержд', 'активен', 'accepted', 'success', 'confirmed', 'valid', 'active'))


def history_row_matches_server(row, server_id):
    """Чужой сервер не подтверждает голос того же персонажа."""
    if row.get('server_id'):
        return str(row['server_id']) == str(server_id)
    if row.get('schema') != 'mmotop':
        return True
    import config
    # Некоторые страницы выводят сервер без ссылки; имя задаётся явно.
    def normalize(text):
        return re.sub(r'\s*[—–-]\s*', '-', _normalized(text))
    if normalize(row.get('server', '')) != normalize(config.MMOTOP_SERVER_NAME):
        raise HistoryFormatError('Сервер истории не содержит ссылки и не совпадает с настроенным именем')
    return str(server_id) == str(config.SERVER_ID)


def history_key(account_id, server_id, row):
    """Ключ строки не зависит от изменяемого текста статуса."""
    value = '|'.join(str(x) for x in (account_id, server_id, row.get('date', ''),
                                     row.get('date_text', row.get('date', '')), row.get('ip', ''),
                                     _normalized(row.get('nickname', ''))))
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def match_votes_to_history(votes: Iterable[dict], rows: list[dict]) -> dict[int, dict]:
    """
    Сопоставить каждую попытку максимум с одной строкой истории.

    Сначала используется точное совпадение даты, ника и IP. Затем для
    ротационных прокси разрешается запасное совпадение по дате и нику.
    Одна строка MMOTOP никогда не подтверждает несколько дублей из БД.
    """
    matches = {}
    used_rows = {i for i, row in enumerate(rows) if not history_row_is_accepted(row)}
    ordered_votes = sorted(votes, key=lambda vote: (vote.get("voted_at", ""), vote.get("id", 0)))

    # Первый проход: точный IP имеет приоритет. Это важно, когда в БД есть
    # несколько попыток одного аккаунта за день, но история содержит одну строку.
    for vote in ordered_votes:
        target_date = _target_date(vote.get("voted_at", ""))
        target_nick = _normalized(vote.get("nickname", ""))
        target_ip = (vote.get("exit_ip") or "").strip()
        if not target_date or not target_ip:
            continue

        for index, row in enumerate(rows):
            if index in used_rows or row.get("date") != target_date:
                continue
            if not history_row_matches_server(row, vote.get('server_id')):
                continue
            if target_nick and _normalized(row.get("nickname", "")) != target_nick:
                continue
            if (row.get("ip") or "").strip() != target_ip:
                continue
            matches[vote["id"]] = row
            used_rows.add(index)
            break

    # Второй проход: MMOTOP может увидеть другой выходной IP ротационного
    # прокси. В этом случае дата и точный ник надёжнее сохранённого IP.
    for vote in ordered_votes:
        if vote.get("id") in matches:
            continue
        target_date = _target_date(vote.get("voted_at", ""))
        target_nick = _normalized(vote.get("nickname", ""))
        if not target_date or not target_nick:
            continue

        for index, row in enumerate(rows):
            if index in used_rows or row.get("date") != target_date:
                continue
            if not history_row_matches_server(row, vote.get('server_id')):
                continue
            if _normalized(row.get("nickname", "")) != target_nick:
                continue
            matches[vote["id"]] = row
            used_rows.add(index)
            break

    return matches
