@echo off
cd /d "%~dp0"
chcp 65001 > nul
call .venv\Scripts\activate.bat
python main.py
pause