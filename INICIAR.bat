@echo off
setlocal
cd /d "%~dp0"
set "FAROL_APP_DIR=%~dp0Farol"
if not exist "%FAROL_APP_DIR%\iniciar_darwin.py" set "FAROL_APP_DIR=%~dp0Darwin"
if not exist "%FAROL_APP_DIR%\iniciar_darwin.py" set "FAROL_APP_DIR=%~dp0"
if not exist "%FAROL_APP_DIR%\iniciar_darwin.py" (
  echo No encuentro los archivos de Farol. Extrae el ZIP completo antes de abrir INICIAR.bat.
  pause
  exit /b 1
)
if exist "%FAROL_APP_DIR%\.venv\Scripts\pythonw.exe" (
  start "" /b "%FAROL_APP_DIR%\.venv\Scripts\pythonw.exe" "%FAROL_APP_DIR%\iniciar_darwin.py" <nul >nul 2>&1
) else (
  where /q pyw.exe
  if errorlevel 1 (
    echo Instala Python 3.12 de 64 bits con el launcher de Windows.
    pause
    exit /b 1
  )
  start "" /b pyw.exe -3.12 "%FAROL_APP_DIR%\iniciar_darwin.py" <nul >nul 2>&1
)
if errorlevel 1 (
  echo.
  echo No se pudo abrir Farol. Revisa el mensaje anterior.
  echo Si no tienes Python, instala Python 3.12 de 64 bits con el launcher de Windows.
  pause
  exit /b 1
)
exit /b 0
