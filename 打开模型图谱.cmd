@echo off
start "" "%~dp0index.html"
where pythonw.exe >nul 2>&1 && start "" /D "%~dp0" pythonw.exe -B "%~dp0scripts\local_update.py" --if-stale
