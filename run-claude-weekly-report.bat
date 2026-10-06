@echo off
chcp 65001 >nul

echo ================================================
echo   Claude Usage Radar
echo ================================================
echo.
echo Updating the usage archive and this week's report...
echo.

set "PYTHON=python"
where python >nul 2>nul || set "PYTHON=%LOCALAPPDATA%\Programs\Python\Python312\python.exe"

set "PYTHONIOENCODING=utf-8"
"%PYTHON%" "%~dp0claude_weekly_report.py" %*

echo.
echo ================================================
echo   Report generation finished.
echo ================================================
echo.
echo Press any key to close this window...
pause >nul
