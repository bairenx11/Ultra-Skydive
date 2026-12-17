@echo off
cd /d "%~dp0"
python -m shydive.main %*
if errorlevel 1 pause
