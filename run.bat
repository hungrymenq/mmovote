@echo off
title MMOVote Bot Launcher
chcp 65001 > nul

echo =========================================
echo       MMOVote Bot - Windows Launcher
echo =========================================

cd /d "%~dp0"

:: Check if Python is installed
python --version >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Python не найден на вашей системе!
    echo Установите Python 3.9+ и добавьте его в PATH.
    pause
    exit /b 1
)

:: Check if virtual environment exists
if not exist "venv" (
    echo [INFO] Виртуальное окружение не найдено. Создание venv...
    python -m venv venv
    if errorlevel 1 (
        echo [ERROR] Не удалось создать виртуальное окружение.
        pause
        exit /b 1
    )
    
    echo [INFO] Активация виртуального окружения...
    call venv\Scripts\activate
    
    echo [INFO] Обновление pip...
    python -m pip install --upgrade pip
    
    echo [INFO] Установка зависимостей из requirements.txt...
    pip install -r requirements.txt
    if errorlevel 1 (
        echo [ERROR] Ошибка при установке зависимостей.
        pause
        exit /b 1
    )
    echo [SUCCESS] Все зависимости установлены.
) else (
    echo [INFO] Активация существующего виртуального окружения...
    call venv\Scripts\activate
)

:: Check if .env file exists
if not exist ".env" (
    echo [WARNING] Файл .env не найден! Копирую из .env.example...
    copy .env.example .env
    echo [WARNING] Пожалуйста, заполните файл .env вашими ключами (BOT_TOKEN, ADMIN_IDS и др.) и запустите батник снова.
    notepad .env
    pause
    exit /b 0
)

echo [INFO] Запуск бота MMOVote...
echo =========================================
python main.py
echo =========================================
echo [INFO] Бот завершил работу.
pause
