@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

taskkill /F /IM "Audio Pulse.exe" >nul 2>&1
timeout /t 1 /nobreak >nul

echo === Audio Pulse (PySide6) build ===

if exist build rmdir /s /q build
if exist dist rmdir /s /q dist
if exist "Audio Pulse.spec" del /q "Audio Pulse.spec"

python -m PyInstaller --noconfirm --clean --onefile --windowed ^
  --name "Audio Pulse" ^
  --icon=icon.ico ^
  --version-file=version.txt ^
  --collect-submodules pycaw ^
  --hidden-import comtypes.stream ^
  --hidden-import PySide6.QtSvg ^
  --exclude-module tkinter ^
  --exclude-module PIL ^
  --add-data "icon.ico;." ^
  --add-data "mute.wav;." ^
  --add-data "unmute.wav;." ^
  --add-data "deafen.wav;." ^
  --add-data "undeafen.wav;." ^
  audio_pulse_qt.py

if errorlevel 1 (
  echo.
  echo [ERROR] Build failed.
  pause
  exit /b 1
)

echo.
echo Done: dist\Audio Pulse.exe
pause
endlocal
