@echo off
chcp 65001 >nul
cd /d "%~dp0"
python main.py
if errorlevel 1 (
  echo.
  echo 程序启动失败。请使用 Python 3.14 并按 README 安装依赖。
  pause
)
