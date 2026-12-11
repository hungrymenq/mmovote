@echo off
setlocal EnableDelayedExpansion
chcp 65001 > nul
title Запуск MMOVote
cd /d "%~dp0"

echo =========================================
echo          Запуск бота MMOVote
echo =========================================

if exist .venv\Scripts\python.exe goto python_ready
python --version >nul 2>&1
if errorlevel 1 (
    echo [ОШИБКА] Python не найден в PATH.
    echo Установите Python 3.10+ и включите Add Python to PATH.
    pause
    exit /b 1
)

:python_ready
if not exist .venv (
    echo [ИНФО] Создание виртуального окружения...
    python -m venv .venv
    if errorlevel 1 (
        echo [ОШИБКА] Не удалось создать виртуальное окружение.
        pause
        exit /b 1
    )
)

call .venv\Scripts\activate.bat

set "REQS_STAMP=.venv\.reqs_installed"
set NEED_REQS=0
if not exist .venv\Lib\site-packages\patchright set NEED_REQS=1
if not exist "%REQS_STAMP%" set NEED_REQS=1
if %NEED_REQS% equ 0 (
    fc /b requirements.txt "%REQS_STAMP%" >nul 2>&1
    if errorlevel 1 set NEED_REQS=1
)

if %NEED_REQS% equ 0 goto deps_ready

echo [ИНФО] Установка или обновление зависимостей...
where uv >nul 2>&1
if errorlevel 1 goto use_pip_deps
uv pip install --python .venv\Scripts\python.exe -r requirements.txt
goto after_deps

:use_pip_deps
python -m pip install --upgrade pip
python -m pip install -r requirements.txt

:after_deps
if errorlevel 1 (
    echo [ОШИБКА] Не удалось установить зависимости.
    pause
    exit /b 1
)
copy /y requirements.txt "%REQS_STAMP%" > nul
echo [ИНФО] Проверка/установка Chromium для Patchright...
python -m patchright install chromium
if errorlevel 1 (
    echo [ОШИБКА] Не удалось установить Chromium.
    pause
    exit /b 1
)

:deps_ready
if exist .env goto env_ready
echo [ВНИМАНИЕ] Файл .env не найден. Создаю его из шаблона.
copy .env.example .env > nul
notepad .env
pause
exit /b 0

:env_ready
set CRASH_COUNT=0

:loop
echo [ИНФО] Запускается контроль бота. Остановка: Ctrl+C.
.venv\Scripts\python.exe -B watchdog.py
set EXIT_CODE=%ERRORLEVEL%

if %EXIT_CODE% equ 5 (
    echo [ИНФО] Перезапуск бота...
    set CRASH_COUNT=0
    timeout /t 1 /nobreak > nul
    goto loop
)

if %EXIT_CODE% equ 0 goto normal_exit
if %EXIT_CODE% equ 130 goto normal_exit
if %EXIT_CODE% equ -1073741510 goto normal_exit

set /a CRASH_COUNT+=1
echo [ВНИМАНИЕ] Бот аварийно завершился с кодом %EXIT_CODE%.
if !CRASH_COUNT! geq 5 (
    echo [ВНИМАНИЕ] Пять аварий подряд. Пауза 60 секунд перед новой попыткой.
    timeout /t 60 /nobreak > nul
    set CRASH_COUNT=0
) else (
    echo [ИНФО] Повторный запуск через 10 секунд...
    timeout /t 10 /nobreak > nul
)
goto loop

:normal_exit
echo [ИНФО] Бот остановлен штатно.
pause
exit /b 0
