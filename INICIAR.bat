@echo off
setlocal
cd /d "%~dp0"
set "DARWIN_APP_DIR=%~dp0Darwin"
if not exist "%DARWIN_APP_DIR%\iniciar_darwin.py" set "DARWIN_APP_DIR=%~dp0"
if not exist "%DARWIN_APP_DIR%\iniciar_darwin.py" (
  echo No encuentro los archivos de Darwin. Extrae el ZIP completo antes de abrir INICIAR.bat.
  pause
  exit /b 1
)
if exist "%DARWIN_APP_DIR%\.venv\Scripts\python.exe" (
  "%DARWIN_APP_DIR%\.venv\Scripts\python.exe" "%DARWIN_APP_DIR%\iniciar_darwin.py"
) else (
  py -3.12 "%DARWIN_APP_DIR%\iniciar_darwin.py"
)
if errorlevel 1 (
  echo.
  echo No se pudo abrir Darwin. Revisa el mensaje anterior.
  echo Si no tienes Python, instala Python 3.12 de 64 bits con el launcher de Windows.
  pause
  exit /b 1
)
exit /b 0
