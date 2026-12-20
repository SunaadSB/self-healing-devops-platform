@echo off
setlocal
cd /d "%~dp0"
py -3.14 -c "import sys" >nul 2>&1
if errorlevel 1 (
  echo Python 3.14 and the Windows Python launcher are required.
  pause
  exit /b 1
)
py -3.14 -c "import fastapi, uvicorn, httpx, psutil, sklearn, pandas, prometheus_client" >nul 2>&1
if errorlevel 1 (
  py -3.14 -m pip install -r benchmarkequirements.txt
  if errorlevel 1 (
    pause
    exit /b 1
  )
)
py -3.14 -m benchmark.demo %*
if errorlevel 1 (
  echo The demo exited with an error. See the message above.
  pause
  exit /b 1
)
