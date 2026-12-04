$ErrorActionPreference = 'Stop'
Push-Location $PSScriptRoot
try {
    foreach ($Tool in @('ffmpeg', 'ffprobe')) {
        if (-not (Get-Command $Tool -ErrorAction SilentlyContinue)) {
            throw "$Tool is missing. Install FFmpeg and add its bin directory to PATH."
        }
        $Version = & $Tool -version
        if ($LASTEXITCODE -ne 0) { throw "$Tool did not start." }
        $Version | Select-Object -First 1
    }

    $Python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
    if (-not (Test-Path $Python)) {
        & python -m venv .venv
        if ($LASTEXITCODE -ne 0) { throw "Virtual environment creation failed." }
    }
    & $Python -m pip --cache-dir .venv/pip-cache install -r requirements.txt
    if ($LASTEXITCODE -ne 0) { throw "Dependency installation failed." }
}
finally {
    Pop-Location
}
