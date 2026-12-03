@echo off
chcp 65001 >nul
cd /d "%~dp0"
title Dubbing Studio

where python >nul 2>nul
if errorlevel 1 (
    echo [LOI] Chua cai Python. Tai tai https://www.python.org/downloads/ va nho tick "Add Python to PATH".
    pause
    exit /b 1
)

where ffmpeg >nul 2>nul
if errorlevel 1 (
    if not exist "%~dp0ffmpeg.exe" (
        echo [CANH BAO] Khong tim thay ffmpeg. Hay cai ffmpeg vao PATH hoac dat ffmpeg.exe va ffprobe.exe cung thu muc voi file nay.
        pause
    ) else (
        set "PATH=%~dp0;%PATH%"
    )
)

if not exist ".venv\Scripts\python.exe" (
    echo Lan dau chay: dang tao moi truong va cai thu vien...
    python -m venv .venv
    if errorlevel 1 ( echo [LOI] Khong tao duoc venv. & pause & exit /b 1 )
    ".venv\Scripts\python.exe" -m pip install --upgrade pip
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt
    if errorlevel 1 ( echo [LOI] Cai thu vien that bai. & pause & exit /b 1 )
)

".venv\Scripts\python.exe" -m pip install -q -r requirements.txt
".venv\Scripts\python.exe" dubbing_app.py
if errorlevel 1 pause
