# Opens Shorts Studio.
#   powershell -ExecutionPolicy Bypass -File scripts\studio.ps1
# -Shortcut makes a double-clickable "Shorts Studio" icon in the project folder
# (copy it to your desktop if you like).
param([switch]$Shortcut)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$pythonw = Join-Path $root '.venv\Scripts\pythonw.exe'
if (-not (Test-Path $pythonw)) { throw 'Run scripts\setup.ps1 first.' }

if ($Shortcut) {
    $path = Join-Path $root 'Shorts Studio.lnk'
    $link = (New-Object -ComObject WScript.Shell).CreateShortcut($path)
    $link.TargetPath = $pythonw
    $link.Arguments = '-m src.main studio'
    $link.WorkingDirectory = $root
    $link.Description = 'Track, generate, approve and measure Shorts'
    $link.Save()
    Write-Host "Created: $path"
    exit 0
}

Start-Process -FilePath $pythonw -ArgumentList '-m', 'src.main', 'studio' -WorkingDirectory $root
