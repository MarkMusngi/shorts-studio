# Creates .venv, installs the packages in requirements.txt (downloads from PyPI),
# then checks the installation and runs the tests. Safe to run again.
#   powershell -ExecutionPolicy Bypass -File scripts\setup.ps1
$ErrorActionPreference = 'Stop'
Set-Location (Split-Path -Parent $PSScriptRoot)

function Assert-Success([string]$Step) {
    if ($LASTEXITCODE -ne 0) { throw "$Step failed (exit code $LASTEXITCODE)." }
}

$python = Join-Path (Get-Location) '.venv\Scripts\python.exe'
if (-not (Test-Path $python)) {
    if (Get-Command py -ErrorAction SilentlyContinue) {
        & py -3 -m venv .venv
    } else {
        & python -m venv .venv
    }
    Assert-Success 'Creating the virtual environment'
}

& $python -c "import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)"
Assert-Success 'Python 3.12 or newer is required; the version check'

& $python -m pip install --disable-pip-version-check -r requirements.txt
Assert-Success 'Installing packages'

& $python -m src.main check
Assert-Success 'The installation check'

& $python -m pytest
Assert-Success 'The tests'
