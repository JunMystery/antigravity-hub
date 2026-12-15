@echo off
setlocal
cd /d "%~dp0"

set "NO_PAUSE=0"
for %%A in (%*) do (
    if /i "%%~A"=="--no-pause" set "NO_PAUSE=1"
)

set "LOG_FILE=%TEMP%\antigravity_setup_%RANDOM%.log"
set "PYTHONPATH=%~dp0launcher;%PYTHONPATH%"

echo ============================================================
echo   Antigravity Hub - Windows Setup
echo ============================================================
echo.

where python >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Python 3.8+ was not found in PATH.
    echo         Install Python from https://www.python.org/ and check "Add python.exe to PATH".
    call :finish 1
    exit /b 1
)

python -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 8) else 1)" >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Python 3.8 or newer is required.
    python --version 2>nul
    call :finish 1
    exit /b 1
)

python -m pip --version >nul 2>&1
if errorlevel 1 (
    echo [ERROR] pip is not available for the active Python installation.
    call :finish 1
    exit /b 1
)

where node >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Node.js 22.5+ was not found in PATH.
    echo         Install Node.js LTS from https://nodejs.org/
    call :finish 1
    exit /b 1
)

node -e "const [maj,min]=process.versions.node.split('.').map(Number); process.exit((maj>22 || (maj===22 && min>=5))?0:1)" >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Node.js 22.5 or newer is required for built-in node:sqlite.
    node --version 2>nul
    call :finish 1
    exit /b 1
)

where npm >nul 2>&1
if errorlevel 1 (
    echo [ERROR] npm was not found in PATH.
    call :finish 1
    exit /b 1
)

echo [1/5] Stopping active Micro-Proxy...
python launcher\main.py --stop-proxy >nul 2>&1
echo [OK] Micro-Proxy stopped or not running.

echo.
echo [2/5] Installing Python dependencies...
python -m pip install --disable-pip-version-check -r requirements.txt >"%LOG_FILE%" 2>&1
if errorlevel 1 (
    echo [ERROR] Failed to install Python dependencies. Log output:
    type "%LOG_FILE%"
    call :cleanup
    call :finish 1
    exit /b 1
)
call :cleanup
echo [OK] Python dependencies installed.

echo.
echo [3/5] Installing Micro-Proxy Node.js dependencies...
pushd proxy >nul
call npm install --no-audit --no-fund --loglevel=error >"%LOG_FILE%" 2>&1
set "NPM_RC=%errorlevel%"
popd >nul
if not "%NPM_RC%"=="0" (
    echo [ERROR] Failed to install Node.js dependencies for proxy. Log output:
    type "%LOG_FILE%"
    call :cleanup
    call :finish 1
    exit /b 1
)
call :cleanup
echo [OK] Micro-Proxy dependencies installed.

echo.
echo [4/5] Initializing and installing Root CA certificate...
python launcher\main.py --install-cert
if errorlevel 1 (
    echo [WARN] System Root CA trust was skipped; bundled ca-bundle.crt fallback remains available.
)

echo.
echo [5/5] Creating Desktop shortcut...
python launcher\main.py --create-shortcut
if errorlevel 1 (
    echo [WARN] Could not create Desktop shortcut automatically.
)

echo.
echo ============================================================
echo   [OK] Setup completed successfully.
echo   Launch via the Desktop shortcut or run "launch.bat".
echo ============================================================
echo.
call :finish 0
exit /b 0

:cleanup
if exist "%LOG_FILE%" del /f /q "%LOG_FILE%" >nul 2>&1
exit /b 0

:finish
if "%NO_PAUSE%"=="0" pause
exit /b %~1
