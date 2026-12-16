@echo off
setlocal

pushd "%~dp0"

echo Updating GFL2 Live2D assets...
echo.
python scripts\live2d_pipeline.py run %*
set "PIPELINE_EXIT=%ERRORLEVEL%"

echo.
if "%PIPELINE_EXIT%"=="0" (
    echo Live2D update completed successfully.
) else (
    echo Live2D update failed with exit code %PIPELINE_EXIT%.
    echo Review the messages above and the run's extraction-report.json.
)

popd
echo.
pause
exit /b %PIPELINE_EXIT%
