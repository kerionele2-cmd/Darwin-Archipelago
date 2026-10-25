@echo off
setlocal
cd /d "%~dp0"
title Darwin Archipelago REMAKE - Setup

echo ============================================
echo       Darwin Archipelago REMAKE - Setup
echo          Python 3.12 de 64 bits
echo ============================================
echo.

py -3.12 -c "import sys; assert sys.version_info[:2] == (3,12) and sys.maxsize > 2**32" >nul 2>&1
if errorlevel 1 (
  echo ERROR: No encontre Python 3.12 de 64 bits mediante el launcher "py".
  echo Comprueba con: py -3.12 --version
  echo.
  pause
  exit /b 1
)

py -3.12 bootstrap_archipelago.py
if errorlevel 1 (
  echo.
  echo La instalacion fallo. Revisa el error de arriba.
  pause
  exit /b 1
)

echo.
pause
