@echo off
rem Builds BeamCoach.exe locally (normally GitHub does this for you).
cd /d "%~dp0"
python -m pip install --upgrade pyinstaller pywebview || goto :err
python -m PyInstaller --noconfirm --clean --onefile --windowed --name BeamCoach --icon web\icon.ico --add-data "web;web" --add-data "beamng_mod;beamng_mod" --collect-all webview beamcoach_app.py || goto :err
dist\BeamCoach.exe --selftest
echo Built dist\BeamCoach.exe
pause
exit /b 0
:err
echo Build failed.
pause
exit /b 1
