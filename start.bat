@echo off
setlocal
cd /d "%~dp0"
title Farol Archipelago REMAKE

if not exist ".venv\Scripts\python.exe" (
  echo No existe .venv. Ejecuta setup.bat primero.
  pause
  exit /b 1
)
if not exist ".env" (
  echo No existe .env. Copia .env.example a .env y configura DISCORD_TOKEN.
  pause
  exit /b 1
)
if not exist "Archipelago\Generate.py" (
  echo No encuentro Archipelago\Generate.py. Ejecuta setup.bat de nuevo.
  pause
  exit /b 1
)

echo Iniciando Farol Archipelago REMAKE...
".venv\Scripts\python.exe" bot.py

echo.
echo El bot se detuvo. Revisa los mensajes anteriores.
pause
