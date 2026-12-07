@echo off
chcp 65001 >nul
cd /d "%~dp0"
rem 真正运行一下来确认是 Python 3（Windows 自带的 python.exe 商店占位程序会运行失败）
set "PY="
py -3 -c "import sys" >nul 2>nul && set "PY=py -3"
if not defined PY python -c "import sys; assert sys.version_info[0] == 3" >nul 2>nul && set "PY=python"
if not defined PY goto nopy
%PY% claude_global_setup.py %*
pause
exit /b
:nopy
echo.
echo 没有找到 Python 3，无法运行。
echo 请从 https://www.python.org/downloads/ 下载安装，安装时勾选“Add python.exe to PATH”，装好后重新双击本文件。
echo.
pause
exit /b 1
