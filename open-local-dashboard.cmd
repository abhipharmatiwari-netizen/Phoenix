@echo off
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\ops\open_local_dashboard.ps1" %*
exit /b %errorlevel%
