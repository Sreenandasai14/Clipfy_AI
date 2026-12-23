@echo off
setlocal
cd /d "%~dp0"

set "PY_EXE=%~dp0.venv\Scripts\python.exe"
if not exist "%PY_EXE%" (
    echo [ERROR] Python virtual environment not found at:
    echo   %PY_EXE%
    pause
    exit /b 1
)

echo ============================================================
echo   Clipify AI Studio - Local GPU Automatic Video Clipper
echo ============================================================
echo   Python: %PY_EXE%
echo   Server: http://127.0.0.1:5000/
echo   Press Ctrl+C to stop the server.
echo ============================================================
echo.

"%PY_EXE%" "%~dp0studio_app.py"
if errorlevel 1 (
    echo.
    echo [ERROR] Clipify AI Studio exited with an error.
    pause
)
