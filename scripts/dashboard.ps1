# Opens the window that lists your videos.
#   powershell -ExecutionPolicy Bypass -File scripts\dashboard.ps1
# -Shortcut makes a double-clickable "Uploader Dashboard" icon in the project folder
# (copy it to your desktop if you like).
param([switch]$Shortcut)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$pythonw = Join-Path $root '.venv\Scripts\pythonw.exe'
if (-not (Test-Path $pythonw)) { throw 'Run scripts\setup.ps1 first.' }

if ($Shortcut) {
    $path = Join-Path $root 'Uploader Dashboard.lnk'
    $link = (New-Object -ComObject WScript.Shell).CreateShortcut($path)
    $link.TargetPath = $pythonw
    $link.Arguments = '-m src.main dashboard'
    $link.WorkingDirectory = $root
    $link.Description = 'Lists the videos of the YouTube uploader'
    $link.Save()
    Write-Host "Created: $path"
    exit 0
}

Start-Process -FilePath $pythonw -ArgumentList '-m', 'src.main', 'dashboard' -WorkingDirectory $root
