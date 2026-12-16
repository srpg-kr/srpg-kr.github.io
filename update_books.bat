@echo off
setlocal
cd /d "%~dp0"

set "BOOKS_CONFIG=scripts\books_pipeline.local.toml"
if not exist "%BOOKS_CONFIG%" set "BOOKS_CONFIG=scripts\books_pipeline.example.toml"

python scripts\books_pipeline.py --config "%BOOKS_CONFIG%" %*
if errorlevel 1 (
    echo.
    echo Books update failed.
    pause
    exit /b 1
)

echo.
echo Books update complete. Run npm run dev to test the story viewer.
pause
