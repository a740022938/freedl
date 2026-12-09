@echo off
rem FreeDL launcher - prefers the packaged exe, falls back to portable python
setlocal
set "HERE=%~dp0"
if exist "%HERE%FreeDL.exe" (
  start "" "%HERE%FreeDL.exe"
  exit /b 0
)
if not exist "%HERE%tools\python\pythonw.exe" (
  echo [ERROR] Neither FreeDL.exe nor tools\python\pythonw.exe was found.
  echo Please copy the WHOLE FreeDL folder, not just part of it.
  pause
  exit /b 1
)
start "" "%HERE%tools\python\pythonw.exe" "%HERE%app\server.py"
exit /b 0