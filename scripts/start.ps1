# Starts the uploader in the background, without a window.
#   powershell -ExecutionPolicy Bypass -File scripts\start.ps1
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

$python = Join-Path $root '.venv\Scripts\python.exe'
$pythonw = Join-Path $root '.venv\Scripts\pythonw.exe'
if (-not (Test-Path $pythonw)) { throw 'Run scripts\setup.ps1 first.' }

& $python -m src.main check
if ($LASTEXITCODE -ne 0) { throw 'Fix the problems above, then start again.' }

Start-Process -FilePath $pythonw -ArgumentList '-m', 'src.main', 'start' -WorkingDirectory $root
Start-Sleep -Seconds 3
& $python -m src.main status
