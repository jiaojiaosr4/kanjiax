@echo off
rem KanjiaX launcher: start the local web app and open the browser.
rem Tries "py" first, then "python", then the bundled interpreter.
cd /d "%~dp0"
py -c "print(1)" >nul 2>nul
if not errorlevel 1 (
  py web.py
  goto done
)
python -c "print(1)" >nul 2>nul
if not errorlevel 1 (
  python web.py
  goto done
)
"%USERPROFILE%\.workbuddy\binaries\python\versions\3.13.12\python.exe" web.py
:done
pause
