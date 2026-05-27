#!/data/data/com.termux/files/usr/bin/bash
# MMOVote Termux Launcher
# Убедитесь, что у вас установлены зависимости:
# pkg install python git chromium
# pip install -r requirements.txt

echo "╔══════════════════════════════════╗"
echo "║     MMOVote — Termux Launcher    ║"
echo "╚══════════════════════════════════╝"

# Перейти в папку проекта
cd "$(dirname "$0")"

# Проверить .env
if [ ! -f .env ]; then
    echo "❌ .env не найден! Копирую из .env.example..."
    cp .env.example .env
    echo "✏️  Отредактируйте .env и запустите снова"
    exit 1
fi

# Установить зависимости если нужно
if [ ! -d "venv" ]; then
    echo "📦 Создаю виртуальное окружение..."
    python -m venv venv
    source venv/bin/activate
    pip install -r requirements.txt
    echo "✅ Зависимости установлены"
else
    source venv/bin/activate
fi

# Проверить Chromium
if ! command -v chromium &> /dev/null; then
    echo "⚠️ Chromium не найден. Установите: pkg install chromium"
    echo "Или укажите путь в CHROMIUM_PATH в .env"
fi

# Запуск
echo "🚀 Запуск бота..."
python main.py
