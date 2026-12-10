"""Сбор пронумерованных промокодов Rebirth и подготовка субботнего запуска."""
import os
import re
import requests
import logging
import json
from collections import Counter, defaultdict
from datetime import datetime, time, timedelta
from threading import Lock
from hashlib import sha256
from urllib.parse import urlsplit
import asyncio

import config
from db.models import close_db, get_db, get_setting, set_setting, get_now

logger = logging.getLogger("mmovote.discord_parser")
_auto_activation_task = None
_promo_scan_lock = Lock()
PROMO_DEADLINE = time(15)
FORM_NUMBERS = range(1, 6)
PROMO_PATTERN = re.compile(r'\b[A-Z0-9]{16}\b', re.ASCII | re.IGNORECASE)
LINK_PATTERN = re.compile(r'https?://(?:forms\.yandex\.ru/|docs\.google\.com/forms/|forms\.gle/)[^\s"\'()<>]+')
NUMBER_PATTERN = re.compile(r'\b(?:промокод|промик|форма|rebirth|event)\s*(?:№|#)?\s*([1-5])(?!\d)', re.IGNORECASE)
LIST_NUMBER_PATTERN = re.compile(r'^\s*(?:№|#)?([1-5])(?:[.):\-]|\s|$)')
REACTION_NAMES = {name: number for number, name in enumerate(('one', 'two', 'three', 'four', 'five'), 1)}


def fetch_discord_messages(token: str, channel_id: str, limit: int = 100) -> list:
    """Fetch recent messages from Discord channel using REST API and User/Bot Token"""
    url = f"https://discord.com/api/v9/channels/{channel_id}/messages?limit={limit}"
    headers = {
        "Authorization": token,
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    }
    try:
        response = requests.get(url, headers=headers, timeout=10)
        if response.status_code == 200:
            return response.json()
        else:
            logger.error(f'API Discord вернул код {response.status_code}: {response.text}')
    except Exception as e:
        logger.error(f'Не удалось получить сообщения Discord: {e}')
    return []


def _reaction_numbers(message):
    numbers = set()
    for reaction in message.get("reactions") or ():
        name = (reaction.get("emoji") or {}).get("name") or ""
        keycap = re.fullmatch(r"([1-5])\ufe0f?\u20e3", name)
        if keycap:
            numbers.add(int(keycap.group(1)))
        elif name.strip(":").lower() in REACTION_NAMES:
            numbers.add(REACTION_NAMES[name.strip(":").lower()])
    return numbers


def _read_discord_candidates(messages):
    """Собирает ссылки, опубликованные коды и признаки связи между ними."""
    entries = []
    codes_by_number = defaultdict(set)
    all_codes = set()
    by_message_id = {}
    for message in sorted(messages, key=lambda item: item.get("timestamp") or ""):
        lines = []
        for line in (message.get("content") or "").splitlines():
            marker = NUMBER_PATTERN.search(line) or LIST_NUMBER_PATTERN.search(line)
            links = LINK_PATTERN.findall(line)
            codes = set(PROMO_PATTERN.findall(LINK_PATTERN.sub(" ", line).upper()))
            lines.append((int(marker.group(1)) if marker else None, links, codes))
        numbers = {number for number, _, _ in lines if number}
        message_number = next(iter(numbers)) if len(numbers) == 1 else None
        codes = set().union(*(codes for _, _, codes in lines))
        links = {promo_form_identity(link): link for _, links, _ in lines for link in links}
        direct = defaultdict(set)
        for number, line_links, line_codes in lines:
            if number or message_number:
                codes_by_number[number or message_number].update(line_codes)
            if len(line_links) == len(line_codes) == 1:
                direct[promo_form_identity(line_links[0])].update(line_codes)
        if len(links) == len(codes) == 1:
            direct[next(iter(links))].update(codes)

        all_codes.update(codes)
        entries.append((message, links, codes, direct))
        if message.get("id"):
            by_message_id[message["id"]] = (links, codes)

    observations = {}
    preceding_codes = set()
    for message, links, codes, direct in entries:
        ref_id = (message.get("message_reference") or {}).get("message_id")
        ref_links, ref_codes = by_message_id.get(ref_id, ({}, set()))
        if len(links) == len(ref_codes) == 1:
            direct[next(iter(links))].update(ref_codes)
        if len(ref_links) == len(codes) == 1 and not links:
            identity, link = next(iter(ref_links.items()))
            details = observations.setdefault(identity, {"link": link, "direct": set(), "nearby": set(), "reactions": set()})
            details["direct"].update(codes)
            continue

        for identity, link in links.items():
            details = observations.setdefault(identity, {"link": link, "direct": set(), "nearby": set(), "reactions": set()})
            details["direct"].update(direct[identity])
            if len(links) == 1 and len(preceding_codes) == 1 and not codes:
                details["nearby"].update(preceding_codes)
            details["reactions"].update(_reaction_numbers(message))
        if links:
            preceding_codes.clear()
        else:
            preceding_codes.update(codes)
    return observations, all_codes, codes_by_number


def filter_today_messages(messages: list) -> list:
    """Filter messages to keep only those sent on the current day in Moscow time"""
    import pytz
    
    today_date = get_now().date()
    filtered = []
    
    for msg in messages:
        ts_str = msg.get("timestamp")
        if not ts_str:
            continue
        try:
            # Handle Z suffix
            if ts_str.endswith("Z"):
                ts_str = ts_str[:-1] + "+00:00"
            dt = datetime.fromisoformat(ts_str)
            
            # Convert to Moscow time
            tz_msk = pytz.timezone("Europe/Moscow")
            dt_msk = dt.astimezone(tz_msk).replace(tzinfo=None)
            
            if dt_msk.date() == today_date:
                filtered.append(msg)
        except Exception as ex:
            logger.error(f'Ошибка parsing message timestamp {ts_str}: {ex}')
            
    return filtered


def reset_promos_on_new_saturday_if_needed():
    """Reset all promo settings in the database on the first run of a new Saturday (Moscow time)"""
    from db.models import get_setting, set_setting
    
    now_msk = get_now()
    if now_msk.weekday() == 5: # Saturday
        today = now_msk.strftime("%Y-%m-%d")
        last_reset = get_setting("last_promo_reset_date", "")
        if last_reset != today:
            logger.info(f'Наступила новая суббота ({today}); обновляем набор промокодов.')
            for i in range(1, 6):
                set_setting(f"promo_code_{i}", "")
                set_setting(f"promo_link_{i}", "")
                set_setting(f"guild_posted_code_{i}", "")
                set_setting(f"guild_posted_link_{i}", "")
            set_setting("last_promo_reset_date", today)
            set_setting("guild_ad_posted_date", "")
            try:
                from bot.handlers import promo_cache
                promo_cache.clear()
            except Exception as cache_ex:
                logger.warning(f'Не удалось clear promo_cache on new Saturday: {cache_ex}')


def save_promo_value(part, number, value):
    """Сохраняет номер и дату, когда значение явно связали с формой."""
    reset_promos_on_new_saturday_if_needed()
    key = f"promo_{part}_{number}"
    today = get_now().date().isoformat()
    verified = _verified_value(today, value) if value else ""
    connection = get_db()
    rows = [(key, value), (f"{key}_verified", verified)]
    with connection:
        connection.executemany("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", rows)


def _verified_value(today, value):
    return f"form-v2:{today}:{value}"


def _inspect_promo_links(observations, codes, now):
    """Один успешный просмотр каждого адреса за день, с паузой после ошибки."""
    from engine.promo_voter import PromoVoterEngine

    engine = None
    inspected = {}
    attempted = 0
    try:
        for identity, details in observations.items():
            digest = sha256(repr(identity).encode("utf-8")).hexdigest()
            key = f"promo_form_read_{now.date().isoformat()}_{digest}"
            cached = json.loads(get_setting(key, "{}"))
            if cached.get("number") in FORM_NUMBERS:
                inspected[identity] = cached
                new_codes = sorted(codes - set(cached["checked"]))
                if new_codes:
                    try:
                        rules = cached.get("rules", {})
                        if rules:
                            if engine is None:
                                engine = PromoVoterEngine()
                            valid_codes = engine.validate_promo_candidates(rules, new_codes)
                        else:
                            valid_codes = new_codes
                        cached["valid"].extend(valid_codes)
                        cached["checked"].extend(new_codes)
                        set_setting(key, json.dumps(cached))
                    except Exception as error:
                        logger.warning("Не удалось проверить новые коды по правилам формы (%s).", type(error).__name__)
                continue
            if cached.get("retry_after", "") > now.isoformat() or attempted >= 8:
                continue
            attempted += 1
            if engine is None:
                engine = PromoVoterEngine()
            try:
                number, valid_codes, rules = engine.inspect_promo_form(details["link"], sorted(codes))
                if number not in FORM_NUMBERS or not isinstance(valid_codes, list) or not isinstance(rules, dict):
                    raise ValueError("Не удалось прочитать заголовок или поле промокода")
                cached = {"number": number, "checked": sorted(codes), "valid": valid_codes, "rules": rules}
                inspected[identity] = cached
            except Exception as error:
                logger.warning("Не удалось проверить страницу промокода (%s).", type(error).__name__)
                cached = {"retry_after": (get_now() + timedelta(minutes=15)).isoformat()}
            set_setting(key, json.dumps(cached))
    finally:
        if engine is not None:
            engine.close_driver()
        close_db()
    return inspected


def _select_published_code(page, details, numbered_codes, published_codes):
    valid = set(page["valid"]) & published_codes
    checked = set(page["checked"])
    rejected = checked - valid
    if rejected and len(valid) == 1 and published_codes <= checked:
        return next(iter(valid))
    explicit = (details["direct"] | numbered_codes) - rejected
    if explicit:
        return next(iter(explicit)) if len(explicit) == 1 else None
    nearby = details["nearby"] - rejected
    return next(iter(nearby)) if len(nearby) == 1 else None


def save_numbered_promo_messages(messages):
    """Сохраняет только однозначные пары, номер которых прочитан с формы."""
    with _promo_scan_lock:
        reset_promos_on_new_saturday_if_needed()
        now = get_now()
        today = now.date().isoformat()
        observations, codes, codes_by_number = _read_discord_candidates(messages)
        for number in codes_by_number:
            key = f"promo_link_{number}"
            saved_link = get_setting(key)
            if LINK_PATTERN.fullmatch(saved_link) and get_setting(f"{key}_verified") == _verified_value(today, saved_link):
                observations.setdefault(promo_form_identity(saved_link), {
                    "link": saved_link, "direct": set(), "nearby": set(), "reactions": set(),
                })
        if not observations:
            return set()
        inspected = _inspect_promo_links(observations, codes, now)
        if get_now().date() != now.date():
            return set()

        by_number = defaultdict(list)
        number_counts = Counter(page["number"] for page in inspected.values())
        for identity, page in inspected.items():
            details = observations[identity]
            number = page["number"]
            if details["reactions"] and number not in details["reactions"]:
                logger.info("Номер на странице формы №%s отличается от реакции Discord.", number)
            code = _select_published_code(page, details, codes_by_number[number], codes)
            if code and number_counts[number] == 1:
                by_number[number].append((code, details["link"]))

        code_counts = Counter(code for pairs in by_number.values() for code, _ in pairs)
        rows = []
        updated_codes = set()
        for number, pairs in by_number.items():
            code, link = pairs[0]
            if code_counts[code] != 1:
                continue
            if get_setting(f"promo_code_{number}") != code:
                updated_codes.add(number)
            for part, value in (("code", code), ("link", link)):
                key = f"promo_{part}_{number}"
                if get_setting(key) != value or get_setting(f"{key}_verified") != _verified_value(today, value):
                    rows.extend(((key, value), (f"{key}_verified", _verified_value(today, value))))
        if rows:
            with get_db() as connection:
                connection.executemany("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", rows)
        return updated_codes


async def collect_discord_promo_messages(messages):
    def collect():
        try:
            return save_numbered_promo_messages(messages)
        finally:
            close_db()

    return await asyncio.to_thread(collect)


def promo_form_identity(link):
    url = urlsplit(link)
    return url.netloc.lower(), url.path.rstrip("/")


def get_ready_promo_forms():
    """Для автозапуска нужны подтверждённые сегодня код и ссылка без дублей."""
    today = get_now().date().isoformat()
    forms = []
    for number in FORM_NUMBERS:
        code = get_setting(f"promo_code_{number}").strip()
        link = get_setting(f"promo_link_{number}").strip()
        if not code or not LINK_PATTERN.fullmatch(link):
            continue
        if (get_setting(f"promo_code_{number}_verified") == _verified_value(today, code)
                and get_setting(f"promo_link_{number}_verified") == _verified_value(today, link)):
            forms.append((number - 1, code, link))
    code_counts = Counter(code for _, code, _ in forms)
    link_counts = Counter(promo_form_identity(link) for _, _, link in forms)
    return [form for form in forms if code_counts[form[1]] == link_counts[promo_form_identity(form[2])] == 1]


async def check_discord_promos(client):
    """Собирает из Discord пары, проверенные по странице формы."""
    token = os.getenv("DISCORD_USER_TOKEN", "").strip()
    channel_id = os.getenv("DISCORD_CHANNEL_ID", "").strip()
    if not token or not channel_id:
        return

    reset_promos_on_new_saturday_if_needed()
    messages = await asyncio.to_thread(fetch_discord_messages, token, channel_id)
    if messages:
        await collect_discord_promo_messages(filter_today_messages(messages))
    await sync_promos_to_guild(client, forms=get_ready_promo_forms())


def _auto_start_marker(form, today):
    index, code, link = form
    identity = sha256(f"{code}:{promo_form_identity(link)}".encode("utf-8")).hexdigest()
    return f"promo_auto_started_{today}_{index + 1}_{identity}"


async def update_promo_collection_status(client, ready, started, now, enabled):
    """Обновляет одно сообщение о сборе за субботу в чате каждого администратора."""
    from pyrogram.errors import MessageIdInvalid, MessageNotModified

    if not ready:
        return
    today = now.date().isoformat()
    found = {form[0] + 1 for form in ready}
    missing = ", ".join(f"№{number}" for number in FORM_NUMBERS if number not in found)
    sent = ", ".join(f"№{number}" for number in started)
    lines = [f"🎁 Промокоды Rebirth · собрано {len(found)}/5",
             "Готовы " + ", ".join(f"№{number}" for number in sorted(found))]
    if missing:
        lines.append(f"Ждём {missing}.")
    if not enabled:
        lines.append("Автозапуск выключен.")
    elif started:
        lines.append(f"В работе или уже обработаны {sent}.")
    elif now.time() < PROMO_DEADLINE and missing:
        lines.append("Полный комплект запустится сразу. В 15:00 МСК запустятся собранные формы.")
    elif not missing:
        lines.append("Полный комплект готов к активации.")
    text = "\n".join(lines)
    digest = sha256(text.encode("utf-8")).hexdigest()
    for admin_id in config.ADMIN_IDS:
        key = f"promo_collection_message_{admin_id}"
        day, _, saved = get_setting(key).partition(":")
        message_id, _, previous_digest = saved.partition(":")
        try:
            if day == today and message_id.isdigit():
                if previous_digest == digest:
                    continue
                try:
                    await client.edit_message_text(admin_id, int(message_id), text)
                except MessageNotModified:
                    pass
                except MessageIdInvalid:
                    message_id = ""
            else:
                message_id = ""
            if not message_id:
                message = await client.send_message(admin_id, text)
                message_id = message.id
            set_setting(key, f"{today}:{message_id}:{digest}")
        except Exception as error:
            logger.warning(f"Не удалось обновить сводку промокодов: {error}")


async def maybe_start_promo_activation(client):
    """До 15:00 ждёт все формы, а затем передаёт только новые готовые пары."""
    from bot import handlers
    from db.models import get_all_promo_nicks
    global _auto_activation_task

    now = get_now()
    if now.weekday() != 5:
        return
    today = now.date().isoformat()
    ready = get_ready_promo_forms()
    markers = [_auto_start_marker(form, today) for form in ready]
    started = [form[0] + 1 for form, key in zip(ready, markers) if get_setting(key) == "1"]
    enabled = get_setting("promo_auto_enabled", "True").lower() == "true"
    running = handlers.promo_activation_in_progress or (
        _auto_activation_task is not None and not _auto_activation_task.done()
    )
    if enabled and not running and (len(ready) == 5 or now.time() >= PROMO_DEADLINE):
        pending = [(form, marker) for form, marker in zip(ready, markers) if form[0] + 1 not in started]
        admin_id = config.ADMIN_IDS[0] if config.ADMIN_IDS else None
        if admin_id is None and pending:
            row = get_db().execute(
                "SELECT tg_id FROM users WHERE is_admin=1 AND status='active' ORDER BY tg_id LIMIT 1"
            ).fetchone()
            admin_id = row["tg_id"] if row else None
        nicks = get_all_promo_nicks() if pending and admin_id else []
        if nicks and admin_id:
            forms, claimed = zip(*pending)
            handlers.promo_cache.load(force=True)
            remaining = tuple(
                form for form in forms if any(not handlers.promo_cache.is_sent(row["nick"], form[0]) for row in nicks)
            )
            if remaining:
                async def _launch_and_track():
                    ok = await handlers.run_promo_activation_task(client, admin_id, forms=remaining)
                    if ok:
                        connection = get_db()
                        with connection:
                            connection.executemany(
                                "INSERT OR IGNORE INTO settings (key, value) VALUES (?, '1')",
                                [(key,) for key in claimed],
                            )
                _auto_activation_task = asyncio.create_task(_launch_and_track())
                started.extend(form[0] + 1 for form in remaining)
                logger.info("Запущена активация форм Rebirth %s", ", ".join(str(form[0] + 1) for form in remaining))
            else:
                connection = get_db()
                with connection:
                    connection.executemany(
                        "INSERT OR IGNORE INTO settings (key, value) VALUES (?, '1')",
                        [(key,) for key in claimed],
                    )
                started.extend(form[0] + 1 for form in forms)

    await update_promo_collection_status(client, ready, sorted(started), now, enabled)


async def post_promo_to_guild(client, form_num: int, promo: str, link: str) -> bool:
    """Post single promo and link to the configured Telegram guild topic"""
    import config
    from db.models import get_setting, set_setting
    from pyrogram.enums import ParseMode

    if not config.GUILD_CHAT_ID:
        return False

    posted_code = get_setting(f"guild_posted_code_{form_num}", "")
    posted_link = get_setting(f"guild_posted_link_{form_num}", "")
    sent_anything = False

    try:
        if posted_code != promo:
            # Message 1: Monospace promo code for easy copying on mobile
            msg1_text = f"🔑 **Промокод №{form_num}:**\n`{promo}`"
            await client.send_message(
                chat_id=config.GUILD_CHAT_ID,
                text=msg1_text,
                reply_to_message_id=config.GUILD_THREAD_ID,
                parse_mode=ParseMode.MARKDOWN
            )
            set_setting(f"guild_posted_code_{form_num}", promo)
            sent_anything = True
        
        # Ссылка имеет отдельную отметку. Если она появилась позже, отправляем
        # только её и не дублируем уже опубликованный промокод.
        if link and posted_link != link:
            msg2_text = f"🔗 **Ссылка на форму №{form_num}:**\n{link}"
            await client.send_message(
                chat_id=config.GUILD_CHAT_ID,
                text=msg2_text,
                reply_to_message_id=config.GUILD_THREAD_ID,
                parse_mode=ParseMode.MARKDOWN,
                disable_web_page_preview=True
            )
            set_setting(f"guild_posted_link_{form_num}", link)
            sent_anything = True
        
        if sent_anything:
            logger.info(f'Промокод №{form_num} синхронизирован с гильдией.')
        return sent_anything
    except Exception as e:
        logger.error(f'Ошибка posting promo #{form_num} на guild chat: {e}')
        return False


async def check_and_post_guild_ad(client):
    """Post final ad message to the guild topic if all 5 promos for today have been posted"""
    import config
    from db.models import get_setting, set_setting
    from pyrogram.enums import ParseMode
    from db.models import get_now

    if not config.GUILD_CHAT_ID:
        return

    # Check if we already sent the ad today
    today = get_now().strftime("%Y-%m-%d")
    last_ad_date = get_setting("guild_ad_posted_date", "")
    if last_ad_date == today:
        return

    # Реклама допустима только после публикации и кода, и ссылки для всех форм.
    all_5_posted = True
    for i in range(1, 6):
        posted_code = get_setting(f"guild_posted_code_{i}", "")
        posted_link = get_setting(f"guild_posted_link_{i}", "")
        current_code = get_setting(f"promo_code_{i}", "")
        current_link = get_setting(f"promo_link_{i}", "")
        if (
            not current_code or not current_link
            or posted_code != current_code or posted_link != current_link
        ):
            all_5_posted = False
            break

    if all_5_posted:
        try:
            ad_text = "🤖 **MMOVote** — зацени и глянь"
            
            await client.send_message(
                chat_id=config.GUILD_CHAT_ID,
                text=ad_text,
                reply_to_message_id=config.GUILD_THREAD_ID,
                parse_mode=ParseMode.MARKDOWN
            )
            set_setting("guild_ad_posted_date", today)
            logger.info('Successfully posted short promo ad на guild chat.')
        except Exception as e:
            logger.error(f'Ошибка posting ad на guild chat: {e}')


async def sync_promos_to_guild(client, *, forms=None) -> int:
    """
    Checks all saved promo codes in the database and posts any unsent ones
    to the Telegram guild chat. Returns count of newly posted promos.
    """
    from db.models import get_setting
    logger.info('Синхронизация сохранённых промокодов с гильдией…')
    
    posted_count = 0
    if forms is None:
        forms = [
            (i - 1, get_setting(f"promo_code_{i}").strip(), get_setting(f"promo_link_{i}").strip())
            for i in FORM_NUMBERS
        ]
    for index, promo, link in forms:
        i = index + 1
        if promo:
            posted_code = get_setting(f"guild_posted_code_{i}", "")
            posted_link = get_setting(f"guild_posted_link_{i}", "")
            needs_code = posted_code != promo
            needs_link = bool(link and posted_link != link)
            if needs_code or needs_link:
                if await post_promo_to_guild(client, i, promo, link):
                    posted_count += 1
            
    await check_and_post_guild_ad(client)
    return posted_count
