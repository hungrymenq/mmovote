@echo off
title MMOVote Bot Launcher
chcp 65001 > nul

cd /d "%~dp0"

echo =========================================
echo       MMOVote Bot - Windows Launcher
echo =========================================

rem Check Python
python --version >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Python не найден на вашей системе!
    echo Пожалуйста, установите Python 3.9+ и обязательно поставьте галочку "Add Python to PATH" при установке.
    pause
    exit /b 1
)

rem Create venv if not exists
if not exist venv (
    echo [INFO] Виртуальное окружение не найдено. Создание venv...
    python -m venv venv
    if errorlevel 1 (
        echo [ERROR] Не удалось создать виртуальное окружение.
        pause
        exit /b 1
    )
)

rem Activate venv
call venv\Scripts\activate

rem Install requirements if seleniumbase is not installed yet
if not exist venv\Lib\site-packages\seleniumbase (
    echo [INFO] Установка зависимостей из requirements.txt...
    python -m pip install --upgrade pip
    pip install -r requirements.txt
    if errorlevel 1 (
        echo [ERROR] Ошибка при установке зависимостей.
        pause
        exit /b 1
    )
    echo [SUCCESS] Все зависимости успешно установлены!
)

rem Check .env
if not exist .env (
    echo [WARNING] Файл .env не найден! Копирую из .env.example...
    copy .env.example .env
    echo [WARNING] Пожалуйста, настройте файл .env вашими ключами (BOT_TOKEN, ADMIN_IDS и др.).
    notepad .env
    pause
    exit /b 0
)

echo [INFO] Запуск бота MMOVote...
echo =========================================
python main.py
if errorlevel 1 (
    echo.
    echo [WARNING] Бот завершился с ошибкой.
)
echo =========================================
pause
