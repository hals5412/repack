@echo off
echo ============================================================
echo  store-zip - install / update
echo ============================================================
echo.

cd /d "%~dp0"

:: [1/4] Check Python (3.11 or later)
python -c "import sys; sys.exit(sys.version_info < (3, 11))" >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Python 3.11 or later not found.
    echo   Install from: https://www.python.org/
    pause
    exit /b 1
)
echo [1/4] Python OK

:: [2/4] Create venv and install pinned packages (requirements.txt)
:: Packages go into .venv so the global Python environment is not changed.
echo [2/4] Installing packages into .venv ...
set "VENV_PY=%~dp0.venv\Scripts\python.exe"
if not exist "%VENV_PY%" python -m venv .venv
if not exist "%VENV_PY%" (
    echo [ERROR] Failed to create .venv
    pause
    exit /b 1
)
"%VENV_PY%" -m pip install --quiet --disable-pip-version-check -r requirements.txt
if errorlevel 1 (
    echo [ERROR] Package installation failed.
    pause
    exit /b 1
)
echo [2/4] Packages OK

:: [3/4] Build exe
echo [3/4] Building exe...
"%VENV_PY%" -m PyInstaller --onefile --console --name store-zip --hidden-import=send2trash --hidden-import=send2trash.win.modern --noconfirm store-zip.py
if errorlevel 1 (
    echo [ERROR] Build failed.
    pause
    exit /b 1
)

if not exist "dist\config.toml" (
    copy /y config.toml dist\config.toml >nul
    echo       config.toml copied.
) else (
    echo       config.toml already exists - skipped to preserve settings.
)
echo [3/4] Build OK

:: [4/4] Register to SendTo
:: Paths are passed through environment variables so that quotes in folder names do not break the command.
echo [4/4] Registering to SendTo...
set "SZ_EXE_PATH=%~dp0dist\store-zip.exe"
set "SZ_WORK_DIR=%~dp0dist"
set "SZ_LNK_PATH=%APPDATA%\Microsoft\Windows\SendTo\store-zip.lnk"
powershell -NoProfile -Command "$ws = New-Object -ComObject WScript.Shell; $sc = $ws.CreateShortcut($env:SZ_LNK_PATH); $sc.TargetPath = $env:SZ_EXE_PATH; $sc.WorkingDirectory = $env:SZ_WORK_DIR; $sc.Description = 'Convert to store ZIP'; $sc.Save()"
if errorlevel 1 (
    echo [ERROR] Failed to register SendTo shortcut.
    pause
    exit /b 1
)
echo [4/4] SendTo OK

echo.
echo ============================================================
echo  Done! Right-click a file - Send to - store-zip
echo ============================================================
echo.
pause
