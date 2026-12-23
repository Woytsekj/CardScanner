@echo off
setlocal
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0start_scanner.ps1" %*
if errorlevel 1 (
    echo.
    echo CardScanner could not start. Review the error above.
    pause
)
endlocal
