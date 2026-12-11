@echo off
setlocal
cd /d "%~dp0"
chcp 65001 > nul

if exist .venv\Scripts\python.exe goto venv_ready
echo [ИНФО] Создание виртуального окружения .venv...
python -m venv .venv
if errorlevel 1 (
    echo [ОШИБКА] Не удалось создать .venv.
    pause
    exit /b 1
)

:venv_ready
call .venv\Scripts\activate.bat
if exist .venv\Lib\site-packages\patchright goto run_app

where uv >nul 2>&1
if errorlevel 1 goto use_pip
uv pip install --python .venv\Scripts\python.exe -r requirements.txt
goto install_browser

:use_pip
python -m pip install -r requirements.txt

:install_browser
python -m patchright install chromium

:run_app
python -B main.py
pause
