@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo No encuentro el entorno del bot. Pon estos archivos en la misma carpeta que Darwin_Panel.bat.
  pause
  exit /b 1
)
".venv\Scripts\python.exe" -u diagnosticar_salas.py
pause
