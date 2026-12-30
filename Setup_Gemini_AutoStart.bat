@echo off
title Nova AI Companion - Enable Auto-Start & Launch

set "PROJECT_DIR=%~dp0"
if "%PROJECT_DIR:~-1%"=="\" set "PROJECT_DIR=%PROJECT_DIR:~0,-1%"
set "PYTHONW=%PROJECT_DIR%\.venv\Scripts\pythonw.exe"
set "SCRIPT=%PROJECT_DIR%\companion_ui.py"
set "STARTUP_LNK=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\AI Companion.lnk"

echo ==================================================
echo   Nova AI Companion (Gemini API + Natural Voice)
echo ==================================================
echo.

echo [1/2] Enabling automatic startup when Windows boots...
powershell -NoProfile -ExecutionPolicy Bypass -Command "$ws = New-Object -ComObject WScript.Shell; $sc = $ws.CreateShortcut($env:STARTUP_LNK); $sc.TargetPath = $env:PYTHONW; $q = [char]34; $sc.Arguments = $q + $env:SCRIPT + $q; $sc.WorkingDirectory = $env:PROJECT_DIR; $sc.Description = 'Nova AI Companion'; $sc.Save()"
if exist "%STARTUP_LNK%" (
    echo       Auto-start enabled!
) else (
    echo [WARN] Could not create Startup shortcut automatically.
)
echo.

echo [2/2] Launching Nova AI Companion...
start "" "%PYTHONW%" "%SCRIPT%"
echo.
echo Done! If this is your first time using Gemini API, paste your free API key
echo into the Settings window that pops up and click "Save & Test Voice".
echo.
timeout /t 4
exit /b 0
