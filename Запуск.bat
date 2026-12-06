@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
title DocLingua

rem Порт можно поменять: set DOCLINGUA_PORT=8080 перед запуском
if not defined DOCLINGUA_PORT set "DOCLINGUA_PORT=8000"
set "PY=.venv\Scripts\python.exe"
set "URL=http://127.0.0.1:%DOCLINGUA_PORT%"

rem --- 1. Окружение Python: только при первом запуске ---
if not exist "%PY%" (
  echo Первый запуск: создаю окружение .venv ...
  py -3 -m venv .venv 2>nul || python -m venv .venv
)
if not exist "%PY%" (
  echo [ОШИБКА] Не найден Python 3.10 или новее. Установите его с python.org и запустите снова.
  pause
  exit /b 1
)
"%PY%" -c "import fastapi, uvicorn, dotenv, fitz, docx, gigachat" 2>nul
if errorlevel 1 (
  echo Ставлю зависимости, это займёт несколько минут ...
  "%PY%" -m pip install -r requirements.txt
)
"%PY%" -c "import fastapi, uvicorn, dotenv, fitz, docx, gigachat" 2>nul
if errorlevel 1 (
  echo [ОШИБКА] Зависимости не установились, смотрите сообщения выше.
  pause
  exit /b 1
)

rem --- 2. Настройки ---
if not exist ".env" (
  copy /y ".env.example" ".env" >nul
  echo Создан файл .env. Для GigaChat впишите туда GIGACHAT_CREDENTIALS, без ключа работает лёгкий Opus.
)

rem --- 3. Уже запущен? ---
netstat -ano | findstr /r /c:":%DOCLINGUA_PORT% .*LISTENING" >nul
if not errorlevel 1 (
  curl -s -m 3 "%URL%/health" | findstr /c:"default_engine" >nul
  if not errorlevel 1 (
    echo DocLingua уже запущен: %URL%/
    if not defined DOCLINGUA_NO_BROWSER start "" "%URL%/"
    ping -n 3 127.0.0.1 >nul
    exit /b 0
  )
  echo [ОШИБКА] Порт %DOCLINGUA_PORT% занят другой программой. Задайте другой: set DOCLINGUA_PORT=8080
  pause
  exit /b 1
)

rem --- 4. Запуск ---
echo.
echo   DocLingua: %URL%/
echo   Остановить: закройте это окно или нажмите Ctrl+C
echo.
if not defined DOCLINGUA_NO_BROWSER start "" powershell -NoProfile -WindowStyle Hidden -Command "Start-Sleep -Seconds 4; Start-Process '%URL%/'"
"%PY%" -m uvicorn doclingua.api:app --env-file .env --host 127.0.0.1 --port %DOCLINGUA_PORT%
pause
