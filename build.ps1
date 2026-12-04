$ErrorActionPreference = 'Stop'
Push-Location $PSScriptRoot
try {
    $Python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
    if (-not (Test-Path $Python)) { throw "Run setup.ps1 first." }
    & $Python -m PyInstaller --noconfirm --clean --onedir --name SeriesSplitStudio --paths . series_split_studio/__main__.py
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed." }
    & .\dist\SeriesSplitStudio\SeriesSplitStudio.exe --help
    if ($LASTEXITCODE -ne 0) { throw "Built executable did not start." }
}
finally {
    Pop-Location
}
