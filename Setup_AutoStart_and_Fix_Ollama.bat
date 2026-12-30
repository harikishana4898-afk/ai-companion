@echo off
setlocal EnableDelayedExpansion
title AI Companion - Setup Auto-Start and Fix Ollama

set "PROJECT_DIR=%~dp0"
if "%PROJECT_DIR:~-1%"=="\" set "PROJECT_DIR=%PROJECT_DIR:~0,-1%"
set "PYTHONW=%PROJECT_DIR%\.venv\Scripts\pythonw.exe"
set "SCRIPT=%PROJECT_DIR%\companion_ui.py"
set "OLLAMA_EXE=%LOCALAPPDATA%\Programs\Ollama\ollama.exe"

echo ==================================================
echo   AI Companion: Fast Ollama + Auto-Start Setup
echo ==================================================
echo.

if not exist "%OLLAMA_EXE%" (
    for /f "delims=" %%i in ('where ollama 2^>nul') do set "OLLAMA_EXE=%%i"
)

if not exist "%OLLAMA_EXE%" (
    echo [ERROR] ollama.exe was not found!
    echo Please run OllamaSetup.exe in this folder first, then run this script again.
    pause
    exit /b 1
)

echo [1/4] Checking if Ollama is running...
"%OLLAMA_EXE%" list >nul 2>&1
if errorlevel 1 (
    echo       Ollama is not running. Starting Ollama server in the background...
    powershell -NoProfile -Command "Start-Process -FilePath $env:OLLAMA_EXE -ArgumentList 'serve' -WindowStyle Hidden"
    set /a TRIES=0
    :wait_ollama
    set /a TRIES+=1
    timeout /t 1 /nobreak >nul
    "%OLLAMA_EXE%" list >nul 2>&1
    if errorlevel 1 (
        if !TRIES! LSS 20 goto wait_ollama
        echo [ERROR] Ollama did not respond after 20 seconds.
        echo         Try opening the Ollama app from Start Menu and running this script again.
        pause
        exit /b 1
    )
)
echo       Ollama is running!
echo.

echo [2/4] Checking for fast local model (llama3.2:1b)...
"%OLLAMA_EXE%" list | findstr /I "llama3.2:1b" >nul 2>&1
if errorlevel 1 (
    echo       Pulling llama3.2:1b (~1.3 GB, much faster on laptop CPU)...
    echo.
    "%OLLAMA_EXE%" pull llama3.2:1b
    if errorlevel 1 (
        echo.
        echo [ERROR] Failed to pull llama3.2:1b. Please check your internet connection and try again.
        pause
        exit /b 1
    )
) else (
    echo       llama3.2:1b is already installed!
)
echo.

echo [3/4] Enabling automatic startup when Windows boots...
set "STARTUP_LNK=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\AI Companion.lnk"
powershell -NoProfile -ExecutionPolicy Bypass -Command "$ws = New-Object -ComObject WScript.Shell; $sc = $ws.CreateShortcut($env:STARTUP_LNK); $sc.TargetPath = $env:PYTHONW; $q = [char]34; $sc.Arguments = $q + $env:SCRIPT + $q; $sc.WorkingDirectory = $env:PROJECT_DIR; $sc.Description = 'Local AI Companion'; $sc.Save()"
if exist "%STARTUP_LNK%" (
    echo       Auto-start enabled! Shortcut created in Windows Startup folder.
) else (
    echo [WARN] Could not create Startup shortcut automatically.
)
echo.

echo [4/4] Launching AI Companion...
start "" "%PYTHONW%" "%SCRIPT%"
echo.
echo All done! Your floating AI Companion is starting up now.
echo - Shout "Nova!" or "Hey Nova, open Chrome" anytime (hands-free).
echo - Click the blue AI circle to speak, or double-click to open Chat.
echo - Right-click -^> Settings to switch to Gemini/Groq or change wake word.
echo - Click the small X badge (or right-click -^> Quit) to close anytime.
echo.
timeout /t 6
exit /b 0
