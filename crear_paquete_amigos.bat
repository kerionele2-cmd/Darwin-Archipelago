@echo off
setlocal
cd /d "%~dp0"
title Darwin - Crear paquete para amigos
if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" crear_paquete_amigos.py %*
) else (
  py -3.12 crear_paquete_amigos.py %*
)
echo.
pause
