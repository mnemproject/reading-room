@echo off
rem Double-click to set up the Reading Room on Windows. Runs setup.ps1 without changing the
rem machine's PowerShell execution policy.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0setup.ps1" %*
set SETUP_EXIT=%ERRORLEVEL%
if not defined CI pause
exit /b %SETUP_EXIT%
