@echo off
setlocal
pushd "%~dp0"

echo Starting the local Live2D viewer...
echo Assets: C:\Assets\l2d-assets\Resources
echo.
echo Press Ctrl+C to stop the server.
echo.
call node_modules\.bin\vite.cmd --host 127.0.0.1 --open /live2d/
set "VITE_EXIT=%ERRORLEVEL%"

popd
if not "%VITE_EXIT%"=="0" pause
exit /b %VITE_EXIT%
