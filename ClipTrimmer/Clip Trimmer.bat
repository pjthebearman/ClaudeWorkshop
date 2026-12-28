@echo off
rem Double-click to choose from your recordings, or drag a video onto this file.
where py >nul 2>nul
if %errorlevel%==0 (py "%~dp0clip_trimmer.py" %1) else (python "%~dp0clip_trimmer.py" %1)
if errorlevel 1 pause
