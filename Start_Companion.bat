@echo off
set "PROJECT_DIR=%~dp0"
if "%PROJECT_DIR:~-1%"=="\" set "PROJECT_DIR=%PROJECT_DIR:~0,-1%"
start "" "%PROJECT_DIR%\.venv\Scripts\pythonw.exe" "%PROJECT_DIR%\companion_ui.py"
exit /b 0
