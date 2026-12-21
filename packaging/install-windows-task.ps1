# Registers (or replaces) the "AirPods bridge" scheduled task: starts the bridge when you log on,
# without a console window. The Windows counterpart of packaging/airpods-bridge.service.
#   powershell -ExecutionPolicy Bypass -File packaging\install-windows-task.ps1 [AA:BB:CC:DD:EE:FF]
# Without an address the bridge uses the AirPods paired in spike-keys.json.
# Remove it with:  Unregister-ScheduledTask -TaskName "AirPods bridge" -Confirm:$false
param([string]$Address = '')

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$pythonw = Join-Path $root '.venv\Scripts\pythonw.exe'
$launcher = Join-Path $root 'packaging\airpods_bridge_windows.pyw'
if (-not (Test-Path $pythonw)) { throw "no virtual environment: $pythonw" }

$action = New-ScheduledTaskAction -Execute $pythonw -Argument ("`"$launcher`" $Address").Trim() -WorkingDirectory $root
$trigger = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
# No time limit, keep running on battery, and one instance only (the UB500 can be opened once).
# Priority 4 = normal (the default, 7, is below normal); the bridge then raises itself to above normal.
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -Priority 4 -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName 'AirPods bridge' -Action $action -Trigger $trigger -Settings $settings `
    -Principal $principal -Description 'AirPods bridge (UB500 + Bumble): stereo and high-quality mic without HFP' -Force | Out-Null
Write-Host "Task 'AirPods bridge' registered: it starts at logon. Log: $root\bridge.log"
Write-Host "Start it now with:  Start-ScheduledTask -TaskName 'AirPods bridge'"
