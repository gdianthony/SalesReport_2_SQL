@echo off
setlocal
cd /d "%~dp0"
set "PROJECT_DIR=%~dp0"

if exist "%~dp0src\scripts\run_pipeline.py" (
    python "%~dp0src\scripts\run_pipeline.py"
) else (
    python "%~dp0run_pipeline.py"
)

if errorlevel 1 (
    echo.
    echo The rebuild stopped because of an error.
)

echo.
pause
endlocal
