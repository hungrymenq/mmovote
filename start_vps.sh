#!/usr/bin/env bash
# MMOVote VPS Launcher
set -e

echo "╔══════════════════════════════════╗"
echo "║      MMOVote — VPS Launcher      ║"
echo "╚══════════════════════════════════╝"

cd "$(dirname "$0")"

# Check .env
if [ ! -f .env ]; then
    echo "❌ .env not found! Copying from .env.example..."
    cp .env.example .env
    echo "✏️  Edit .env and restart"
    exit 1
fi

# Create venv if needed
if [ ! -d "venv" ]; then
    echo "📦 Creating virtual environment..."
    python3 -m venv venv
    source venv/bin/activate
    pip install -r requirements.txt
    playwright install chromium
    echo "✅ Dependencies installed"
else
    source venv/bin/activate
fi

# Create required dirs
mkdir -p screenshots logs

# Check for updates
echo "🔄 Checking for updates..."
git pull 2>/dev/null || echo "Not a git repository or no updates"

# Run
echo "🚀 Starting bot..."
exec python main.py
