# MMOVote — Automated voting bot for all.mmotop.ru

Telegram-бот для автоматического голосования за сервера на all.mmotop.ru.
Поддерживает мультиаккаунтность, ротацию прокси, QapTcha слайдер и Cloudflare Turnstile.

## Возможности

- 🤖 **Telegram Bot** — админ-панель + пользовательский кабинет
- 🗳 **Авто-голосование** — логин → слайдер → капча → голос → логаут
- 🔄 **Ротация прокси** — свой прокси на каждый аккаунт
- 📸 **Скриншоты** — подтверждение каждого голоса
- ✅ **Верификация** — проверка засчитанности через 1 час
- 📊 **Статистика** — ежедневные отчеты в Telegram
- 🔄 **Авто-обновление** — через `git pull` из Telegram
- 📱 **Termux + VPS** — работает на обеих платформах

## Установка

### VPS (Ubuntu/Debian)
```bash
git clone https://github.com/hungrymenq/mmovote.git
cd mmovote
pip install -r requirements.txt
playwright install chromium
cp .env.example .env
# Заполните .env
python main.py
```

### Termux (Android)
```bash
pkg update && pkg upgrade
pkg install python git chromium
git clone https://github.com/hungrymenq/mmovote.git
cd mmovote
pip install -r requirements.txt
cp .env.example .env
# Заполните .env
python main.py
```

## .env настройки
```
BOT_TOKEN=your_telegram_bot_token
ADMIN_IDS=123456789,987654321
GITHUB_REPO=https://github.com/hungrymenq/mmovote.git
PROXY_FILE=proxies.txt
DATABASE=mmovote.db
CHROMIUM_PATH=/usr/bin/chromium  # Для Termux
```

## Команды бота

### Админ
- `/start` — Главное меню
- `/admin` — Админ-панель
- `/vote_now` — Запустить голосование сейчас
- `/stop` — Остановить голосование
- `/status` — Статус всех аккаунтов
- `/update` — Обновить бота с GitHub
- `/add_account` — Добавить аккаунт
- `/add_proxy` — Добавить прокси
- `/report` — Отчет за сегодня

### Пользователь
- `/me` — Мой профиль
- `/link_account` — Привязать свой аккаунт
- `/my_votes` — Мои голоса
- `/proof` — Последний скриншот
