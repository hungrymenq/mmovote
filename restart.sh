#!/usr/bin/env bash
# MMOVote auto-restart script
# Called by the bot's "Обновить бота" function

cd "$(dirname "$0")"
sleep 1

# Activate virtual environment if it exists
if [ -d "venv" ]; then
    echo "[restart] Activating virtual environment..."
    source venv/bin/activate
fi

echo "[restart] Starting bot..."
exec python main.py
