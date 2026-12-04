# Makes Windows start the uploader every time you sign in to Windows.
#   powershell -ExecutionPolicy Bypass -File scripts\install_task.ps1
#   powershell -ExecutionPolicy Bypass -File scripts\install_task.ps1 -Remove
# -Show prints what would be registered and changes nothing.
param(
    [switch]$Remove,
    [switch]$Show,
    [string]$TaskName = 'AI-YouTube-Automation'
)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$pythonw = Join-Path $root '.venv\Scripts\pythonw.exe'

if ($Remove) {
    if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
        & (Join-Path $PSScriptRoot 'stop.ps1')
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Host "Removed the task '$TaskName'."
    } else {
        Write-Host "There is no task '$TaskName'."
    }
    exit 0
}

if (-not (Test-Path $pythonw)) { throw 'Run scripts\setup.ps1 first.' }

$user = "$env:USERDOMAIN\$env:USERNAME"
$action = New-ScheduledTaskAction -Execute $pythonw -Argument '-m src.main start' -WorkingDirectory $root
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) `
    -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
# runs as you, without administrator rights: your saved sign-ins are readable only by you
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited

if ($Show) {
    Write-Host "Task name:  $TaskName"
    Write-Host "Runs:       $pythonw -m src.main start"
    Write-Host "In folder:  $root"
    Write-Host "As:         $user (no administrator rights)"
    Write-Host "When:       each time you sign in to Windows"
    exit 0
}

try {
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
        -Settings $settings -Principal $principal -Force `
        -Description 'Uploads and schedules YouTube videos from the input folders.' | Out-Null
} catch {
    throw "Windows refused to create the task: $($_.Exception.Message) If it says access is denied, run this once in PowerShell opened as administrator."
}
Start-ScheduledTask -TaskName $TaskName
Write-Host "Installed and started the task '$TaskName'."
Write-Host 'To stop it for good, run this script with -Remove.'
