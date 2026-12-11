@echo off
cd /d "%~dp0"
start "" /b python server.py
timeout /t 2 /nobreak >nul
where msedge >nul 2>nul
if %errorlevel%==0 (
  start "" msedge --app=http://127.0.0.1:8080
) else (
  where chrome >nul 2>nul
  if %errorlevel%==0 (
    start "" chrome --app=http://127.0.0.1:8080
  ) else (
    start "" http://127.0.0.1:8080
  )
)
