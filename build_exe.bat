@echo off
REM EE471 Load Flow Tool - builds the Windows .exe with PyInstaller.
REM Double-click this file. The result is dist\EE471_LoadFlow.exe
cd /d "%~dp0"
set PY=C:\Python313\python.exe

if not exist "%PY%" (
    echo Python not found at %PY%. Edit the PY line in this file.
    pause
    exit /b 1
)

REM numpy and scipy must be installed, otherwise the .exe builds but fails at start
"%PY%" -c "import numpy, scipy" >nul 2>&1
if errorlevel 1 (
    echo numpy/scipy not found - installing...
    "%PY%" -m pip install -r requirements.txt
)

REM Install PyInstaller only if it is missing for this Python
"%PY%" -m PyInstaller --version >nul 2>&1
if errorlevel 1 (
    echo PyInstaller not found - installing...
    "%PY%" -m pip install pyinstaller
)

"%PY%" -m PyInstaller --onefile --windowed --clean --noconfirm --name EE471_LoadFlow loadflow_app.py
if errorlevel 1 (
    echo.
    echo BUILD FAILED - see the messages above.
    pause
    exit /b 1
)

echo.
echo Done: dist\EE471_LoadFlow.exe
pause
