@echo off
setlocal
cd /d "%~dp0"
python -I -B painel_local.py --abrir
if errorlevel 1 pause
