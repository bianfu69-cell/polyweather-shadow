@echo off
setlocal
chcp 65001 >nul
set PYTHONUTF8=1
pushd "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo [错误] 未找到虚拟环境 .venv\Scripts\python.exe
    pause
    popd
    endlocal
    exit /b 1
)

if /i "%~1"=="--console" goto :console_mode

if not exist ".venv\Scripts\pythonw.exe" (
    echo [错误] 未找到虚拟环境 .venv\Scripts\pythonw.exe
    pause
    popd
    endlocal
    exit /b 1
)

echo 正在启动 PolyWeather 量化终端...
start "" ".venv\Scripts\pythonw.exe" launch.pyw
set "EXIT_CODE=%errorlevel%"
popd
endlocal & exit /b %EXIT_CODE%

:console_mode
echo 正在以控制台调试模式启动 PolyWeather 量化终端...
".venv\Scripts\python.exe" launch.pyw
set "EXIT_CODE=%errorlevel%"
if %EXIT_CODE% neq 0 (
    echo.
    echo [错误] 终端异常退出，退出码: %EXIT_CODE%
    pause
)
popd
endlocal & exit /b %EXIT_CODE%
