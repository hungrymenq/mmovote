#!/data/data/com.termux/files/usr/bin/bash
# ==============================================================
# Termux Master Watchdog — супервизор для запущенных процессов
# Ставит wake-lock, показывает notification, перезапускает упавшие
# ==============================================================

set -e

# Конфиг — добавь свои процессы сюда
PROCESSES=(
    "mmovote:python main.py:/data/data/com.termux/files/home/mmovote"
    "hermes:hermes gateway run:/data/data/com.termux/files/home/.hermes/hermes-agent"
    # "my_bot:python bot.py:/data/data/com.termux/files/home/myproject"
)

# PID файлы
WATCHDOG_PID_FILE="/data/data/com.termux/files/home/.termux_watchdog.pid"
NOTIFICATION_ID="termux_watchdog"

# ==============================================================

log() {
    echo "[$(date '+%H:%M:%S')] $*"
    echo "[$(date '+%H:%M:%S')] $*" >> /data/data/com.termux/files/home/watchdog.log
}

ensure_wake_lock() {
    # Wake-lock — не даёт телефону уснуть глубоким сном
    if ! termux-wake-lock 2>/dev/null; then
        log "⚠️ termux-wake-lock не сработал (возможно уже активен)"
    else
        log "🔒 Wake-lock acquired"
    fi
}

ensure_notification() {
    # Persistent notification — ключ для Android 14!
    # Удерживает Termux в статусе "foreground service"
    if command -v termux-notification &>/dev/null; then
        termux-notification \
            --id "$NOTIFICATION_ID" \
            --title "🛡️ Watchdog Active" \
            --content "MMOVote + Hermes под защитой" \
            --priority max \
            --ongoing \
            --button1 "📊 Status" \
            --button1-action "echo 'Watchdog running...'" \
            2>/dev/null || true
        log "🔔 Persistent notification set"
    else
        log "⚠️ termux-notification не найден. Установи: pkg install termux-api"
    fi
}

get_pid() {
    local name="$1"
    local cmd="$2"
    # Ищем процесс по имени и команде
    ps aux 2>/dev/null | grep -v grep | grep -F "$cmd" | awk '{print $2}' | head -1
}

is_running() {
    local pid="$1"
    [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null
}

start_process() {
    local name="$1"
    local cmd="$2"
    local workdir="$3"
    
    log "▶️ Запускаю $name: $cmd"
    
    cd "$workdir" 2>/dev/null || {
        log "❌ Папка $workdir не найдена для $name"
        return 1
    }
    
    # Запускаем с полным отвязыванием от терминала
    # nohup + stdin=/dev/null + stdout/stderr в файл
    nohup setsid -w bash -c "$cmd" \
        > "/data/data/com.termux/files/home/logs/${name}.log" \
        2>&1 &
    #        < /dev/null \
    
    local new_pid=$!
    log "✅ $name запущен (PID: $new_pid)"
    return 0
}

check_processes() {
    for entry in "${PROCESSES[@]}"; do
        IFS=':' read -r name cmd workdir <<< "$entry"
        
        local pid=$(get_pid "$name" "$cmd")
        
        if is_running "$pid"; then
            log "✅ $name RUNNING (PID: $pid)"
        else
            log "❌ $name DOWN — перезапускаю..."
            
            # Проверяем, не висит ли zombie
            local zombie_pid=$(ps aux 2>/dev/null | grep "$cmd" | grep "Z" | awk '{print $2}')
            if [ -n "$zombie_pid" ]; then
                kill -9 "$zombie_pid" 2>/dev/null || true
                sleep 1
            fi
            
            start_process "$name" "$cmd" "$workdir"
        fi
    done
}

cleanup() {
    log "🛑 Watchdog stopping..."
    if command -v termux-notification-remove &>/dev/null; then
        termux-notification-remove "$NOTIFICATION_ID" 2>/dev/null || true
    fi
    rm -f "$WATCHDOG_PID_FILE"
    exit 0
}

# ==============================================================
# MAIN LOOP
# ==============================================================

# Проверка дубля
if [ -f "$WATCHDOG_PID_FILE" ]; then
    old_pid=$(cat "$WATCHDOG_PID_FILE")
    if is_running "$old_pid"; then
        # Смотрим что это за процесс
        old_name=$(ps -p "$old_pid" -o comm= 2>/dev/null)
        if [ "$old_name" = "bash" ] || [ "$old_name" = "watchdog" ]; then
            log "⚠️ Watchdog уже запущен (PID: $old_pid)"
            log "   Убей старый: kill $old_pid"
            log "   Или запусти заново"
            exit 0
        fi
    fi
    rm -f "$WATCHDOG_PID_FILE"
fi

echo $$ > "$WATCHDOG_PID_FILE"

trap cleanup SIGINT SIGTERM SIGHUP EXIT

log "╔══════════════════════════════════════╗"
log "║     Termux Watchdog v2.0             ║"
log "║     PID: $$                           ║"
log "╚══════════════════════════════════════╝"
log ""

# Первичный запуск всех процессов
for entry in "${PROCESSES[@]}"; do
    IFS=':' read -r name cmd workdir <<< "$entry"
    pid=$(get_pid "$name" "$cmd")
    if ! is_running "$pid"; then
        start_process "$name" "$cmd" "$workdir"
    fi
done

# Основной цикл проверки
ensure_wake_lock
ensure_notification

CHECK_INTERVAL=30  # проверка каждые 30 секунд

while true; do
    check_processes
    # Обновляем notification раз в минуту (чтобы не спамить)
    if [ $((SECONDS % 60)) -lt 30 ]; then
        ensure_notification
    fi
    sleep "$CHECK_INTERVAL"
done
