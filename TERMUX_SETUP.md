# 📱 Инструкция по установке MMOVote на Termux (Android)

## 1. Подготовка Termux

```bash
# Обновить пакеты
pkg update && pkg upgrade -y

# Выдать разрешения на хранилище (чтобы бот мог сохранять скриншоты)
termux-setup-storage

# Установить необходимые пакеты
pkg install python git chromium -y

# Проверить Python
python --version
# Должно быть Python 3.10 или выше
```

## 2. Создать папку проекта и скачать код

```bash
# Создать папку для проектов (если нет)
mkdir -p ~/projects

# Перейти в неё
cd ~/projects

# Скачать проект из репозитория
git clone https://github.com/yourusername/yourrepo.git

# Перейти в папку проекта
cd mmovote
```

## 3. Создать виртуальное окружение и установить зависимости

```bash
# Создать venv
python -m venv venv

# Активировать venv
source venv/bin/activate

# Обновить pip
pip install --upgrade pip

# Установить зависимости проекта
pip install -r requirements.txt

# Установить SeleniumBase (отдельно, если нужно)
pip install seleniumbase --upgrade
```

## 4. Создать файл .env с настройками

```bash
# Скопировать шаблон
cp .env.example .env

# Отредактировать .env
nano .env
```

### Что писать в .env:

```
# ⚠️ ЭТО ГЛАВНЫЙ ФАЙЛ НАСТРОЕК

# 1. ТОКЕН БОТА — получить у @BotFather в Telegram
#    Напиши @BotFather → /newbot → имя → юзернейм → получишь токен
BOT_TOKEN=7981234567:AAEf9hG8kLmNoPqRsTuVwXyZ0123456789

# 2. ТВОЙ ID В TELEGRAM — узнать у @userinfobot
#    Напиши @userinfobot → /start → он покажет твой ID
ADMIN_IDS=123456789

# 3. ОСТАЛЬНОЕ МОЖНО НЕ ТРОГАТЬ (настройки по умолчанию)
DATABASE=mmovote.db
VOTE_DELAY_MIN=45
VOTE_DELAY_MAX=90
SERVER_ID=29150
MMOTOP_URL=https://all.mmotop.ru
GITHUB_REPO=https://github.com/yourusername/yourrepo.git
```

Нажми `Ctrl+X` → `Y` → `Enter` чтобы сохранить.

## 5. Проверить Chromium (важно!)

```bash
# Проверить что Chromium установлен
which chromium
# Должно показать: /data/data/com.termux/files/usr/bin/chromium

# Если не показывает — установить:
pkg install chromium

# Проверить что он запускается (должно открыться окно)
chromium --version
```

## 6. Запустить бота

```bash
# Убедись что ты в папке проекта
cd ~/projects/mmovote

# Активируй venv (если ещё не активирован)
source venv/bin/activate

# Запусти
python main.py
```

Если всё правильно — бот напишет в консоли:
```
✅ Database initialized
✅ Scheduler started
🤖 Bot started! Waiting for commands...
```

## 7. Настройка бота через Telegram

Открой бота в Telegram и напиши `/admin`

### Добавить аккаунты:
1. Нажми «➕ Добавить аккаунт»
2. Отправь сообщение в формате:
   ```
   email1@mail.ru:пароль1:НикВИгре1
   email2@mail.ru:пароль2:НикВИгре2
   ```
   Можно сразу много, каждый с новой строки.

### Добавить прокси:
1. Нажми «➕ Добавить прокси»
2. Отправь прокси, каждый с новой строки:
   ```
   http://user:pass@1.2.3.4:8080
   socks5://user:pass@5.6.7.8:1080
   ```
   ✅ Форматы: `http://user:pass@host:port`, `socks5://user:pass@host:port`, `host:port`

### Запустить голосование:
1. Нажми «▶ Запустить»
2. Бот начнет обрабатывать аккаунты по одному
3. По каждому аккаунту придет результат со скриншотом
4. Задержка между аккаунтами: 45-90 секунд

## 8. Как сделать чтобы бот работал постоянно

### Способ 1: Через tmux (рекомендуется)

```bash
# Установить tmux
pkg install tmux -y

# Создать сессию
tmux new -s mmovote

# Запустить бота (как в шаге 6)
cd ~/projects/mmovote && source venv/bin/activate && python main.py

# Отключиться от сессии: Ctrl+B, потом D
# Вернуться в сессию: tmux attach -t mmovote
# Закрыть сессию: Ctrl+B, потом :kill-session
```

### Способ 2: Через screen

```bash
pkg install screen -y
screen -S mmovote
# запускаешь бота
# Отключиться: Ctrl+A, D
# Вернуться: screen -r mmovote
```

### Способ 3: Через termux-services (автозапуск)

```bash
# Установить termux-services
pkg install termux-services -y

# Создать сервис
mkdir -p ~/.termux/boot
```

Создать файл `~/.termux/boot/mmovote`:
```bash
#!/data/data/com.termux/files/usr/bin/bash
cd ~/projects/mmovote
source venv/bin/activate
python main.py >> logs/termux_boot.log 2>&1
```

```bash
chmod +x ~/.termux/boot/mmovote
```

## 9. Команды бота

| Команда | Описание |
|---------|----------|
| `/start` | Главное меню |
| `/admin` | Админ-панель |
| `/vote_now` | Запустить голосование сейчас |
| `/stop` | Остановить голосование |
| `/status` | Статус всех аккаунтов |
| `/update` | Обновить бота из репозитория (делает git pull) |
| `/report` | Отчет за сегодня |

## 10. Обновление бота

Когда код в репозитории обновится, ты можешь обновить бота одной командой в Telegram:

```
/admin → «🔄 Обновить бота»
```

Или вручную:
```bash
cd ~/projects/mmovote
git pull
```

## 11. Важные моменты

### Питание телефона:
- Termux не работает в фоне, если телефон заблокирован
- Нужно **отключить оптимизацию батареи** для Termux:
  - Настройки → Приложения → Termux → Батарея → "Без ограничений"

### Wi-Fi:
- Телефон должен быть подключен к Wi-Fi постоянно
- Настройки Wi-Fi → "Держать Wi-Fi включенным в спящем режиме"
- Лучше раздать интернет с другого устройства или использовать безлимит

### Обрыв соединения:
- Если голосование прервалось — просто запусти снова
- Бот начнет с тех аккаунтов, которые ещё не голосовали сегодня

### Скриншоты:
- Хранятся в папке `screenshots/`
- Можно скачать через Telegram / файловый менеджер
