@echo off
setlocal EnableExtensions
title CF_Speedtest_Tool

cd /d "%~dp0..\.."

if not exist "output" mkdir "output"
set "LAUNCHER_LOG=%CD%\output\launcher-windows.log"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "CF_XRAY_CORE=%CD%\src\cores\Xray-windows-64\xray.exe"

> "%LAUNCHER_LOG%" echo Windows launcher started.
>> "%LAUNCHER_LOG%" echo Work dir: %CD%
>> "%LAUNCHER_LOG%" echo Xray core: %CF_XRAY_CORE%

echo ================================================
echo    CF_Speedtest_Tool - Windows Launcher
echo ================================================
echo.
echo Work dir:
echo   %CD%
echo.
echo Launcher log:
echo   output\launcher-windows.log
echo Runtime log:
echo   output\speedtest_run.log
echo Results:
echo   output\speed_results.txt
echo.

if not exist "src\speedtest.py" (
    echo ERROR: src\speedtest.py was not found in this folder.
    >> "%LAUNCHER_LOG%" echo ERROR: src\speedtest.py was not found.
    goto done
)

if not exist "%CF_XRAY_CORE%" (
    echo ERROR: Xray core was not found:
    echo   %CF_XRAY_CORE%
    >> "%LAUNCHER_LOG%" echo ERROR: Xray core was not found.
    goto done
)

if not exist "input\ip.txt" (
    echo WARNING: input\ip.txt was not found. speedtest.py will create an example file.
    >> "%LAUNCHER_LOG%" echo WARNING: input\ip.txt was not found.
)

echo Checking Python...
>> "%LAUNCHER_LOG%" echo Checking python command...
python -c "import sys; raise SystemExit(0 if sys.version_info[0] == 3 else 1)" >nul 2>nul
if "%errorlevel%"=="0" (
    >> "%LAUNCHER_LOG%" echo Using command: python -u src\speedtest.py
    echo Python OK. Starting speed test...
    echo.
    python -u src\speedtest.py
    >> "%LAUNCHER_LOG%" echo speedtest.py exit code: %errorlevel%
    goto done
)

>> "%LAUNCHER_LOG%" echo python command was not usable. Checking py launcher...
py -3 -c "import sys; raise SystemExit(0 if sys.version_info[0] == 3 else 1)" >nul 2>nul
if "%errorlevel%"=="0" (
    >> "%LAUNCHER_LOG%" echo Using command: py -3 -u src\speedtest.py
    echo Python launcher OK. Starting speed test...
    echo.
    py -3 -u src\speedtest.py
    >> "%LAUNCHER_LOG%" echo speedtest.py exit code: %errorlevel%
    goto done
)

echo ERROR: Python 3 was not found or could not run.
echo Install Python 3, then enable "Add python.exe to PATH".
>> "%LAUNCHER_LOG%" echo ERROR: Python 3 was not found or could not run.

:done
echo.
echo Finished. Check these files:
echo   output\launcher-windows.log
echo   output\speedtest_run.log
echo   output\speed_results.txt
echo.
pause
endlocal
