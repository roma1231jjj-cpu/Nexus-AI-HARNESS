@echo off
rem Nexus-AI-HARNESS: поднять демон и открыть окно приложения (с проверкой, что демон жив)
setlocal
chcp 65001 >nul
cd /d "%~dp0"
set "PORT=8848"
if not "%~1"=="" set "PORT=%~1"
powershell -NoProfile -Command "if($env:PORT -match '^[0-9]{1,5}$' -and [int]$env:PORT -ge 1 -and [int]$env:PORT -le 65535){exit 0}else{exit 1}"
if %errorlevel% neq 0 (
  echo Некорректный порт: "%PORT%"
  pause
  exit /b 2
)
set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" set PY=python

rem уже запущен?
powershell -NoProfile -Command "try{ $r=Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 http://127.0.0.1:%PORT%/api/health; $j=$r.Content|ConvertFrom-Json; if($r.StatusCode -eq 200 -and $j.ok -eq $true){exit 0}else{exit 1} }catch{exit 1}"
if %errorlevel% neq 0 (
  echo Запускаю демон Nexus...
  start "Nexus-AI-HARNESS daemon" /min "%PY%" run.py %PORT%
)

rem ждём готовности до 60 секунд: MCP и хуки могут стартовать долго
powershell -NoProfile -Command "$ok=$false; for($i=0;$i -lt 60;$i++){ try{ $r=Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 http://127.0.0.1:%PORT%/api/health; $j=$r.Content|ConvertFrom-Json; if($r.StatusCode -eq 200 -and $j.ok -eq $true){$ok=$true; break} }catch{}; Start-Sleep -Milliseconds 1000 }; if($ok){exit 0}else{exit 1}"
if %errorlevel% neq 0 (
  echo.
  echo Демон не поднялся за 60 секунд. Последние строки data\daemon.log:
  powershell -NoProfile -Command "if(Test-Path 'data\daemon.log'){Get-Content 'data\daemon.log' -Tail 15}"
  echo.
  pause
  exit /b 1
)

rem интерфейс: отдельное окно, если есть Chrome/Edge, иначе — браузер по умолчанию
set "CHROME=%ProgramFiles%\Google\Chrome\Application\chrome.exe"
if not exist "%CHROME%" set "CHROME=%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe"
if not exist "%CHROME%" set "CHROME=%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"
if exist "%CHROME%" (
  start "" "%CHROME%" --app=http://127.0.0.1:%PORT%/ --window-size=1440,940
) else (
  start "" "http://127.0.0.1:%PORT%/"
)
endlocal
