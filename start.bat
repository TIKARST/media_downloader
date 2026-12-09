@echo off
title Media Downloader
echo ========================================
echo   Media Downloader - Local Launcher
echo ========================================
echo.

cd /d "%~dp0"

python app.py

if errorlevel 1 (
    echo.
    echo [ERROR] Failed to start. Please make sure Python and dependencies are installed.
    echo Run: pip install -r requirements.txt
    pause
)
