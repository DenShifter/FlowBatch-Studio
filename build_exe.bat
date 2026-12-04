@echo off
rem Builds FlowBatchStudio.exe (one file, no console) from flowbatch\launcher.py.
rem Run it on Windows in the project folder.
rem The exe packs only the program code (run.py, flowbatch, webui, chrome_extension, assets,
rem requirements files) from build\bundle_data. Heavy libraries (torch, torchaudio, transformers,
rem chatterbox, numpy, pytest, matplotlib) are NOT packed: the launcher creates .venv itself.
setlocal EnableExtensions
cd /d "%~dp0"

set "STAGE=%~dp0build\bundle_data"

set "BUILD_PY="
set "BUILD_VENV=%~dp0.build_venv"

if exist "%BUILD_VENV%\Scripts\python.exe" (
  set "BUILD_PY=%BUILD_VENV%\Scripts\python.exe"
  goto :have_python
)

where py >nul 2>nul && (
  py -3.11 -c "import sys" >nul 2>nul && set "BASE_PY=py -3.11"
)
if not defined BASE_PY (
  where py >nul 2>nul && (
    py -3.12 -c "import sys" >nul 2>nul && set "BASE_PY=py -3.12"
  )
)
if not defined BASE_PY (
  where py >nul 2>nul && (
    py -3.10 -c "import sys" >nul 2>nul && set "BASE_PY=py -3.10"
  )
)
if not defined BASE_PY (
  where python >nul 2>nul && set "BASE_PY=python"
)
if not defined BASE_PY (
  echo Python 3.10-3.12 not found. Install it from python.org and run build_exe.bat again.
  pause
  exit /b 1
)

echo Creating build environment: %BUILD_VENV%
%BASE_PY% -m venv "%BUILD_VENV%"
if errorlevel 1 (
  echo Could not create the build environment.
  pause
  exit /b 1
)
set "BUILD_PY=%BUILD_VENV%\Scripts\python.exe"

:have_python
"%BUILD_PY%" -c "import PyInstaller, pystray, PIL" >nul 2>nul
if errorlevel 1 (
  echo Installing build tools: PyInstaller, pystray, Pillow...
  "%BUILD_PY%" -m pip install --upgrade pip --no-input
  "%BUILD_PY%" -m pip install -r requirements-build.txt --no-input
  if errorlevel 1 (
    echo Could not install the build tools.
    pause
    exit /b 1
  )
)

rem Start from empty build and dist folders: the staging copy must not hold old files.
if exist "%~dp0build" rd /s /q "%~dp0build"
if exist "%~dp0dist" rd /s /q "%~dp0dist"

echo Staging program files into build\bundle_data...
mkdir "%STAGE%" 2>nul
copy /y "run.py" "%STAGE%\run.py" >nul
if errorlevel 1 (
  echo Could not copy run.py.
  pause
  exit /b 1
)
copy /y "requirements.txt" "%STAGE%\requirements.txt" >nul
copy /y "requirements-local-tts.txt" "%STAGE%\requirements-local-tts.txt" >nul
if errorlevel 1 (
  echo Could not copy the requirements files.
  pause
  exit /b 1
)
rem robocopy: exit codes 0-7 mean success; 8 and above mean a real error.
robocopy "%~dp0flowbatch" "%STAGE%\flowbatch" /E /XD __pycache__ DATA logs .venv .build_venv tests .git /XF *.pyc /NFL /NDL /NJH /NJS /NP >nul
if errorlevel 8 (
  echo Could not copy the flowbatch folder.
  pause
  exit /b 1
)
robocopy "%~dp0webui" "%STAGE%\webui" /E /XD __pycache__ DATA logs .venv .build_venv tests .git /XF *.pyc /NFL /NDL /NJH /NJS /NP >nul
if errorlevel 8 (
  echo Could not copy the webui folder.
  pause
  exit /b 1
)
robocopy "%~dp0chrome_extension" "%STAGE%\chrome_extension" /E /XD __pycache__ DATA logs .venv .build_venv tests .git /XF *.pyc /NFL /NDL /NJH /NJS /NP >nul
if errorlevel 8 (
  echo Could not copy the chrome_extension folder.
  pause
  exit /b 1
)
robocopy "%~dp0assets" "%STAGE%\assets" /E /XD __pycache__ DATA logs .venv .build_venv tests .git /XF *.pyc /NFL /NDL /NJH /NJS /NP >nul
if errorlevel 8 (
  echo Could not copy the assets folder.
  pause
  exit /b 1
)

echo Building FlowBatchStudio.exe...
"%BUILD_PY%" -m PyInstaller --noconfirm --onefile --noconsole ^
  --name FlowBatchStudio ^
  --icon "%~dp0assets\flowbatch.ico" ^
  --add-data "%STAGE%;." ^
  --distpath "%~dp0dist" --workpath "%~dp0build\pyinstaller" --specpath "%~dp0build" ^
  --hidden-import pystray._win32 ^
  --exclude-module torch --exclude-module torchaudio --exclude-module transformers ^
  --exclude-module chatterbox --exclude-module numpy --exclude-module pytest --exclude-module matplotlib ^
  flowbatch\launcher.py
if errorlevel 1 (
  echo Build failed. See the output above.
  pause
  exit /b 1
)

copy /y "dist\FlowBatchStudio.exe" "FlowBatchStudio.exe" >nul
if errorlevel 1 (
  echo Could not copy FlowBatchStudio.exe to the project folder.
  pause
  exit /b 1
)

rem Remove the build leftovers: build\ (staging and PyInstaller work files) and dist\.
rd /s /q "%~dp0build" 2>nul
rd /s /q "%~dp0dist" 2>nul

echo Done: %~dp0FlowBatchStudio.exe
for %%F in ("%~dp0FlowBatchStudio.exe") do echo Size: %%~zF bytes
endlocal
exit /b 0
