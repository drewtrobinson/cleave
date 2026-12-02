@echo off
setlocal
rem Builds dist\Cleave.exe - a single portable file that needs no Python.
cd /d "%~dp0"

set "PY="
where py >nul 2>nul && set "PY=py -3"
if not defined PY where python >nul 2>nul && set "PY=python"
if not defined PY (
  echo Python wasn't found. Install it from https://www.python.org/downloads/ and run this again.
  pause & exit /b 1
)

echo [1/3] Setting up a private build environment...
if not exist ".build-venv\Scripts\python.exe" %PY% -m venv .build-venv || goto :fail
set "VPY=.build-venv\Scripts\python.exe"

echo [2/3] Installing build tools (PyInstaller, pystray, Pillow, cryptography)...
"%VPY%" -m pip install --quiet --upgrade pip || goto :fail
"%VPY%" -m pip install --quiet pyinstaller pystray pillow cryptography || goto :fail

echo [3/3] Building Cleave.exe...
"%VPY%" -m PyInstaller --noconfirm --clean --log-level WARN Cleave.spec || goto :fail

if exist "release" rmdir /s /q "release"
mkdir "release\Cleave"
copy /y "dist\Cleave.exe" "release\Cleave\" >nul
xcopy /e /i /q /y "extension" "release\Cleave\Browser Extension" >nul
copy /y "PORTABLE-README.txt" "release\Cleave\README.txt" >nul

echo.
echo Done: release\Cleave\Cleave.exe
echo Copy the release\Cleave folder anywhere (even a USB stick) and run Cleave.exe.
start "" "release\Cleave"
pause
exit /b 0

:fail
echo.
echo The build failed - see the messages above.
pause
exit /b 1
