@echo off
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"

set "venv_python=%~dp0.venv\Scripts\python.exe"
if /i "%~1"=="--check" goto :check_only
if not exist "%venv_python%" (
    py -3 -c "import sys, sysconfig; assert sys.version_info >= (3, 12) and sysconfig.get_platform() == 'win-amd64'" >nul 2>nul
    if errorlevel 1 (
        python -c "import sys, sysconfig; assert sys.version_info >= (3, 12) and sysconfig.get_platform() == 'win-amd64'" >nul 2>nul
        if errorlevel 1 (
            echo Install 64-bit Python 3.12 or later from https://www.python.org/downloads/windows/
            goto :failed
        )
        python -m venv "%~dp0.venv"
    ) else (
        py -3 -m venv "%~dp0.venv"
    )
    if errorlevel 1 goto :failed
)
set "PATH=%~dp0.venv\Scripts;%PATH%"
"%venv_python%" -c "from importlib.metadata import version; from pathlib import Path; import maa, numpy, PIL; reqs=[l.strip() for l in Path('requirements.txt').read_text(encoding='utf-8').splitlines() if l.strip() and not l.strip().startswith('#')]; assert all(version(p).lstrip('v') == v for p, v in (r.split('==', 1) for r in reqs))" >nul 2>nul
if errorlevel 1 (
    "%venv_python%" -m pip --disable-pip-version-check install --only-binary=:all: -r requirements.txt
    if errorlevel 1 goto :failed
)

if /i "%~1"=="--cli" (
    "%venv_python%" "%~dp0tools\prepare_windows.py" --cli
    if errorlevel 1 goto :failed
    "%venv_python%" "%~dp0main.py" --list
    if errorlevel 1 goto :failed
    exit /b 0
)

if /i "%~1"=="--repair" (
    "%venv_python%" "%~dp0tools\prepare_windows.py" --repair
    if errorlevel 1 goto :failed
    exit /b 0
)

"%venv_python%" "%~dp0tools\prepare_windows.py"
if errorlevel 1 (
    echo To repair GUI installation, run: "%~nx0" --repair
    echo To prepare the command-line version, run this script with --cli.
    goto :failed
)
if /i "%~1"=="--setup-only" exit /b 0

set "launcher="
for /f "usebackq delims=" %%I in (`.venv\Scripts\python.exe tools\prepare_windows.py --print-launcher`) do set "launcher=%%I"
if not defined launcher goto :failed
if not exist "%launcher%" goto :failed
start "" "%launcher%"
exit /b 0

:check_only
if exist "%venv_python%" goto :check_venv
py -3 -c "import sys, sysconfig; assert sys.version_info >= (3, 12) and sysconfig.get_platform() == 'win-amd64'" >nul 2>nul
if not errorlevel 1 goto :check_py3
python -c "import sys, sysconfig; assert sys.version_info >= (3, 12) and sysconfig.get_platform() == 'win-amd64'" >nul 2>nul
if not errorlevel 1 goto :check_python
echo Install 64-bit Python 3.12 or later from https://www.python.org/downloads/windows/
exit /b 1

:check_venv
"%venv_python%" "%~dp0tools\prepare_windows.py" --check
if errorlevel 1 exit /b 1
exit /b 0

:check_py3
py -3 "%~dp0tools\prepare_windows.py" --check
if errorlevel 1 exit /b 1
exit /b 0

:check_python
python "%~dp0tools\prepare_windows.py" --check
if errorlevel 1 exit /b 1
exit /b 0

:failed
if not "%~1"=="" exit /b 1
pause
exit /b 1
