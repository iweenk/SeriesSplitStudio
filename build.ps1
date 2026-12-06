$ErrorActionPreference = 'Stop'
Push-Location $PSScriptRoot
try {
    $Python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
    if (-not (Test-Path $Python)) { throw "Run setup.ps1 first." }
    & $Python -m PyInstaller --noconfirm --clean --onedir --windowed --name SeriesSplitStudio --collect-data faster_whisper --copy-metadata faster-whisper --copy-metadata ctranslate2 --copy-metadata av --hidden-import numpy.fft --paths . series_split_studio/gui/__main__.py
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed." }
}
finally {
    Pop-Location
}
