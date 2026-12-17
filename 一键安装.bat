@echo off
chcp 65001 >nul
setlocal
title Minecraft Java 版自动安装（PCL）

set "PY=python"
where python >nul 2>nul
if errorlevel 1 (
  if exist "%LOCALAPPDATA%\Programs\Python\Python313\python.exe" (
    set "PY=%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
  ) else (
    echo 未找到 Python，请先安装 Python 3.10+ 并勾选 Add to PATH。
    pause
    exit /b 1
  )
)

rem 不带参数 = 自动查询并下载最新正式版；已有版本和已有文件一律不动。
"%PY%" "%~dp0install_mc.py" %*
set "RC=%ERRORLEVEL%"
echo.
if not "%RC%"=="0" echo 安装失败，错误码 %RC%。
pause
exit /b %RC%
