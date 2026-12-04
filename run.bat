@echo off
setlocal
pushd "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo Run setup.ps1 first.
    popd
    exit /b 1
)
if "%~1"=="" (
    ".venv\Scripts\python.exe" -m series_split_studio.gui
) else (
    ".venv\Scripts\python.exe" -m series_split_studio %*
)
set "STUDIO_EXIT_CODE=%errorlevel%"
popd
exit /b %STUDIO_EXIT_CODE%
