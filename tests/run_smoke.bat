@echo off
chcp 65001 >nul
rem 改完代码先跑这个：全在临时目录 + 临时端口，不碰正式数据
rem   run_smoke.bat            全跑（约 20 秒）
rem   run_smoke.bat -k pause   只跑名字带 pause 的用例
rem   run_smoke.bat --keep     保留临时目录便于排查
"%~dp0..\tools\python\python.exe" "%~dp0smoke.py" %*
echo.
pause
