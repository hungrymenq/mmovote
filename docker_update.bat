@echo off
title MMOVote Docker Update & Launcher
cd /d "%~dp0"

echo ==================================================
echo   MMOVote Docker — Updating and Launching...
echo ==================================================
echo.

echo [1/3] Pulling latest code from repository...
git pull
if %errorlevel% neq 0 (
    echo [ERROR] Git pull failed! Please check your git installation or internet connection.
    pause
    exit /b %errorlevel%
)
echo.

echo [2/3] Rebuilding and starting Docker container...
docker compose up -d --build
if %errorlevel% neq 0 (
    echo [ERROR] Docker compose command failed! Make sure Docker Desktop is running.
    pause
    exit /b %errorlevel%
)
echo.

echo [3/3] Showing logs (Press Ctrl+C to exit log view)...
echo ==================================================
docker compose logs -f mmovote-bot

pause
