@echo off
setlocal EnableExtensions
cd /d "%~dp0"

echo === Installing AI Libraries for SOC Vision AI Local Edition (Python 3.12) ===

set "PY_EXE="
set "PY_ARGS="

for %%P in (
  "%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
  "%LOCALAPPDATA%\Python\pythoncore-3.12-64\python.exe"
  "%ProgramFiles%\Python312\python.exe"
  "C:\Python312\python.exe"
  "%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
  "%LOCALAPPDATA%\Python\pythoncore-3.11-64\python.exe"
) do (
  if exist "%%~P" (
    "%%~P" -c "import sys" >nul 2>nul
    if not errorlevel 1 (
      set "PY_EXE=%%~P"
      goto :DO_INSTALL
    )
  )
)

py -3.12 -c "import sys" >nul 2>nul
if not errorlevel 1 (
  set "PY_EXE=py"
  set "PY_ARGS=-3.12"
  goto :DO_INSTALL
)

python -c "import sys" >nul 2>nul
if not errorlevel 1 (
  set "PY_EXE=python"
  goto :DO_INSTALL
)

echo [ERROR] Python 3.12 not found. Please run START_SOC_AI.bat first to install Python 3.12.
pause
exit /b 1

:DO_INSTALL
echo Using Python: %PY_EXE% %PY_ARGS%
"%PY_EXE%" %PY_ARGS% -m pip install --upgrade opencv-python ultralytics torchvision easyocr requests onnxruntime openvino rapidocr-onnxruntime
if not exist config.json (
  copy config.example.json config.json >nul
  echo.
  echo [INFO] Created default config.json. You can edit NVR6 settings at http://localhost:8088
)
echo.
echo === Done ===
pause
