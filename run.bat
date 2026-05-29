@echo off
title MMOVote Bot Launcher

cd /d "%~dp0"

echo =========================================
echo       MMOVote Bot - Windows Launcher
echo =========================================

rem Check Python
python --version >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Python was not found in your PATH!
    echo Please install Python 3.9+ and check the 'Add Python to PATH' box.
    pause
    exit /b 1
)

rem Create venv if not exists
if not exist venv (
    echo [INFO] Virtual environment not found. Creating venv...
    python -m venv venv
    if errorlevel 1 (
        echo [ERROR] Failed to create virtual environment.
        pause
        exit /b 1
    )
)

rem Activate venv
call venv\Scripts\activate

rem Install requirements if seleniumbase is not installed
if not exist venv\Lib\site-packages\seleniumbase (
    echo [INFO] Installing dependencies from requirements.txt...
    python -m pip install --upgrade pip
    pip install -r requirements.txt
    if errorlevel 1 (
        echo [ERROR] Error installing dependencies.
        pause
        exit /b 1
    )
    echo [SUCCESS] All dependencies installed successfully!
)

rem Check .env
if not exist .env (
    echo [WARNING] .env file not found! Copying from .env.example...
    copy .env.example .env
    echo [WARNING] Please configure your .env file in Notepad.
    notepad .env
    pause
    exit /b 0
)

:loop
echo [INFO] Starting MMOVote Bot...
echo =========================================
python main.py
set EXIT_CODE=%ERRORLEVEL%
echo =========================================

if %EXIT_CODE% equ 5 (
    echo [INFO] Restarting bot in the same window...
    echo =========================================
    timeout /t 1 /nobreak > nul
    goto loop
)

if %EXIT_CODE% neq 0 (
    echo.
    echo [WARNING] Bot exited with error (Code: %EXIT_CODE%).
)
pause
