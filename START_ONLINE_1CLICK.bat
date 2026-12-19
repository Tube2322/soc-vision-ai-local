@echo off
setlocal EnableExtensions
cd /d "%~dp0"

call :FIND_PYTHON
if defined PY_EXE goto :LAUNCH

echo ============================================================
echo   Python 3.12 was not found on this PC.
echo ============================================================
echo.
set /p ANS="Install Python 3.12 automatically via winget now? (Y/N): "
if /i "%ANS%"=="Y" (
  echo Installing Python 3.12 ...
  winget install -e --id Python.Python.3.12 --accept-package-agreements --accept-source-agreements
  call :FIND_PYTHON
  if defined PY_EXE goto :LAUNCH
  echo.
  echo Installation finished. Please double-click START_ONLINE_1CLICK.bat again.
  pause
  exit /b 0
)

echo Please download and install Python 3.12 from:
echo   https://www.python.org/downloads/
pause
exit /b 1

:LAUNCH
if defined PY_ARGS (
  start "" "%PY_EXE%" %PY_ARGS% "%~dp0soc_local_launcher.py" --online --watchdog
) else (
  start "" "%PY_EXE%" "%~dp0soc_local_launcher.py" --online --watchdog
)
exit /b 0

:FIND_PYTHON
set "PY_EXE="
set "PY_ARGS="

for %%P in (
  "%LOCALAPPDATA%\Programs\Python\Python312\pythonw.exe"
  "%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
  "%LOCALAPPDATA%\Python\pythoncore-3.12-64\pythonw.exe"
  "%LOCALAPPDATA%\Python\pythoncore-3.12-64\python.exe"
  "%ProgramFiles%\Python312\pythonw.exe"
  "%ProgramFiles%\Python312\python.exe"
  "C:\Python312\pythonw.exe"
  "C:\Python312\python.exe"
  "%LOCALAPPDATA%\Programs\Python\Python311\pythonw.exe"
  "%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
  "%LOCALAPPDATA%\Python\pythoncore-3.11-64\pythonw.exe"
  "%LOCALAPPDATA%\Python\pythoncore-3.11-64\python.exe"
) do (
  if exist "%%~P" (
    "%%~P" -c "import sys" >nul 2>nul
    if not errorlevel 1 (
      set "PY_EXE=%%~P"
      exit /b 0
    )
  )
)

pyw -3.12 -c "import sys" >nul 2>nul
if not errorlevel 1 (
  set "PY_EXE=pyw"
  set "PY_ARGS=-3.12"
  exit /b 0
)

py -3.12 -c "import sys" >nul 2>nul
if not errorlevel 1 (
  set "PY_EXE=py"
  set "PY_ARGS=-3.12"
  exit /b 0
)

pyw -3 -c "import sys" >nul 2>nul
if not errorlevel 1 (
  set "PY_EXE=pyw"
  set "PY_ARGS=-3"
  exit /b 0
)

py -3 -c "import sys" >nul 2>nul
if not errorlevel 1 (
  set "PY_EXE=py"
  set "PY_ARGS=-3"
  exit /b 0
)

pythonw -c "import sys" >nul 2>nul
if not errorlevel 1 (
  set "PY_EXE=pythonw"
  exit /b 0
)

python -c "import sys" >nul 2>nul
if not errorlevel 1 (
  set "PY_EXE=python"
  exit /b 0
)
exit /b 1
