@echo off
rem Crit & Quip - Daily Clips: start the queue + paste window (and open it in the browser)
cd /d "%~dp0"
start "" "C:\Python315\pythonw.EXE" "%~dp0launch_daily_clips.pyw"
