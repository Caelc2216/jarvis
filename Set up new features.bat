@echo off
rem Questions for features that came with an update.
title Jarvis - new features
cd /d "%~dp0"
set "PY=py"
py -c "" >nul 2>&1 || set "PY=python"
"%PY%" jarvis.py features
echo.
pause
