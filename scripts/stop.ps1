# Asks the background uploader to stop and waits for it.
#   powershell -ExecutionPolicy Bypass -File scripts\stop.ps1
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

$python = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path $python)) { throw 'Run scripts\setup.ps1 first.' }

& $python -m src.main stop
exit $LASTEXITCODE
