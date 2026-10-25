@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\pythonw.exe" (
  echo No existe .venv. Ejecuta setup.bat primero.
  pause
  exit /b 1
)
rem pythonw = sin ventana de consola; la ventana de Darwin Panel es la unica que se ve.
start "" ".venv\Scripts\pythonw.exe" darwin_panel.py
