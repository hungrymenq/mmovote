@echo off
setlocal
chcp 65001 > nul
cd /d "%~dp0"
set "MMOVOTE_SHOW_WORKER_LOGS=1"
call "%~dp0run.bat"
