@echo off
set "STARTUP_LNK=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\AI Companion.lnk"
if exist "%STARTUP_LNK%" (
    del /F /Q "%STARTUP_LNK%"
    echo AI Companion auto-start has been disabled.
) else (
    echo AI Companion auto-start was not enabled.
)
pause
