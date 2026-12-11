@echo off
title Harley's - Kitchen Hygiene
echo ======================================================================
echo   Harley's - Kitchen Hygiene
echo   Opening at: http://localhost:8186
echo ======================================================================
cd /d "%~dp0backend"
python ppe_tracker.py
pause
