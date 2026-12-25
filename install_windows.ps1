# Installs the AirPods bridge on Windows, from the folder this file is in:
#   powershell -ExecutionPolicy Bypass -File install_windows.ps1
# Safe to run again: it only does what is missing, and never touches the pairing keys.
#   -NoAutostart  prepare and check everything, without the logon task or the "airpods" command
#   -Force        replace a logon task or an "airpods" command that belongs to another copy
# Three things stay manual, and it tells you when: Zadig, VB-CABLE and pairing.
param([switch]$NoAutostart, [switch]$Force)

$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$python = Join-Path $root '.venv\Scripts\python.exe'
$taskName = 'AirPods bridge'
$todo = @()

function Write-Step([string]$text) { Write-Host "`n== $text" -ForegroundColor Cyan }
function Write-Ok([string]$text) { Write-Host "   ok: $text" -ForegroundColor Green }

# Native programs write progress to stderr: judge them by their exit code only.
function Invoke-Native([string]$what, [scriptblock]$command) {
    $ErrorActionPreference = 'Continue'
    & $command | Out-Host
    if ($LASTEXITCODE -ne 0) {
        Write-Host "`n$what failed (exit code $LASTEXITCODE)." -ForegroundColor Red
        Write-Host "If the bridge is running from this folder, stop it and try again: Stop-ScheduledTask -TaskName '$taskName'"
        exit 1
    }
}

function Test-Python312 {
    if (-not (Get-Command py -ErrorAction SilentlyContinue)) { return $false }
    $ErrorActionPreference = 'Continue'
    & py -3.12 -c 'pass' 2>$null | Out-Null
    return $LASTEXITCODE -eq 0
}

Write-Step 'Required programs'
$missing = @()
if (-not (Test-Path $python) -and -not (Test-Python312)) {
    $missing += 'Python 3.12:            winget install Python.Python.3.12'
}
if ($missing) {
    Write-Host 'Missing. Install these, open a new terminal and run this again:' -ForegroundColor Yellow
    $missing | ForEach-Object { Write-Host "   $_" }
    exit 1
}
Write-Ok 'nothing missing'

Write-Step 'Python environment'
if (-not (Test-Path $python)) { Invoke-Native 'Creating .venv' { & py -3.12 -m venv "$root\.venv" } }
Invoke-Native 'Installing the Python packages' {
    & $python -m pip install --quiet --disable-pip-version-check -r "$root\requirements.txt"
}
Write-Ok '.venv'

Write-Step 'Audio codecs'
Invoke-Native 'Loading the microphone decoder' { & $python "$root\eld_decoder.py" --check }
Invoke-Native 'Loading the SBC encoder' { & $python "$root\sbc_encoder.py" }
Write-Ok 'microphone decoder and SBC encoder'

Write-Step 'Bluetooth adapter'
$transport = if ($env:SPIKE_TRANSPORT) { $env:SPIKE_TRANSPORT } else { 'usb:2357:0604' }
if ($transport -match '^usb:([0-9A-Fa-f]{4}):([0-9A-Fa-f]{4})') {
    $usbId = "$($Matches[1]):$($Matches[2])"
    $pattern = "USB\VID_$($Matches[1])&PID_$($Matches[2])\*"
    $adapter = @(Get-PnpDevice -PresentOnly | Where-Object { $_.InstanceId -like $pattern })
    if (-not $adapter) {
        $todo += "Plug in the dedicated adapter ($usbId). Another model: setx SPIKE_TRANSPORT usb:VID:PID"
    } elseif ($adapter | Where-Object { $_.Service -eq 'WinUSB' }) {
        Write-Ok "$usbId uses WinUSB"
    } else {
        $todo += "Give the adapter the WinUSB driver with Zadig (https://zadig.akeo.ie): Options > List All Devices > the one whose USB ID is $usbId > WinUSB > Replace Driver. Check the ID: on the wrong device, Windows loses its own Bluetooth."
    }
} else {
    Write-Host "   not checked: SPIKE_TRANSPORT is $transport"
}
if ($env:SPIKE_TRANSPORT -and $env:SPIKE_TRANSPORT -notin @(
        [Environment]::GetEnvironmentVariable('SPIKE_TRANSPORT', 'User'),
        [Environment]::GetEnvironmentVariable('SPIKE_TRANSPORT', 'Machine'))) {
    $todo += "SPIKE_TRANSPORT is only set in this terminal, so the logon task will not see it: setx SPIKE_TRANSPORT $transport"
}

Write-Step 'Audio devices'
$devices = & {
    $ErrorActionPreference = 'Continue'
    & $python "$root\win_backend.py" devices
}
if ($devices -match '^everything found') {
    Write-Ok 'speaker output and VB-CABLE'
} else {
    $devices | Out-Host
    $todo += 'Fix the audio device named above. Microphone cable: install VB-CABLE (https://vb-audio.com/Cable/) and restart. Speaker: pick an output you do not use, setx PODS_SPEAKER "part of its name", and open a new terminal.'
}
$consent = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore\microphone'
foreach ($key in $consent, "$consent\NonPackaged") {
    if ((Get-ItemProperty $key -ErrorAction SilentlyContinue).Value -eq 'Deny') {
        $todo += 'Allow desktop apps to use the microphone: Settings > Privacy & security > Microphone.'
        break
    }
}

Write-Step 'Pairing'
if (Test-Path "$root\spike-keys.json") {
    Write-Ok 'spike-keys.json'
} else {
    $todo += @"
Pair the AirPods with the adapter, once:
     .venv\Scripts\python airpods_spike.py scan                     (case open: shows the address)
     .venv\Scripts\python airpods_spike.py pair AA:BB:CC:DD:EE:FF   (case button held until it blinks white)
   Already paired with this same adapter on another system or folder? Do NOT pair again, that
   invalidates the other key: copy spike-keys.json and airpods-keys.json here instead.
"@
}

if ($todo) {
    Write-Host "`nAlmost there. Do this and run this again:" -ForegroundColor Yellow
    $todo | ForEach-Object { Write-Host " - $_" }
    exit 1
}
if ($NoAutostart) {
    Write-Host "`nReady. Start the bridge by hand with: .venv\Scripts\python airpods_bridge.py" -ForegroundColor Green
    exit 0
}

Write-Step '"airpods" command'
$command = Join-Path $env:LOCALAPPDATA 'Microsoft\WindowsApps\airpods.cmd'  # a folder already in PATH
$target = "$root\packaging\airpods.cmd"
if ((Test-Path $command) -and -not $Force -and -not (Get-Content $command -Raw).Contains($target)) {
    Write-Host "   left alone: $command belongs to another copy (-Force replaces it)" -ForegroundColor Yellow
} else {
    # cmd reads batch files in the OEM code page: accents in the path need it
    Set-Content $command "@call `"$target`" %*" -Encoding Oem
    Write-Ok 'airpods, airpods mic on|off|auto'
}

Write-Step 'Start at logon'
$task = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
$ours = $task -and ([string]$task.Actions[0].Arguments).Contains("$root\packaging\")
if ($task -and -not $ours -and -not $Force) {
    Write-Host "   left alone: the task '$taskName' runs another copy, in $($task.Actions[0].WorkingDirectory) (-Force replaces it)" -ForegroundColor Yellow
    exit 0
}
if ($task -and -not $ours) {  # one copy at a time can open the adapter
    Stop-ScheduledTask -TaskName $taskName
    for ($i = 0; $i -lt 20 -and (Get-ScheduledTask -TaskName $taskName).State -eq 'Running'; $i++) { Start-Sleep -Milliseconds 500 }
}
if (-not $ours) { & "$root\packaging\install-windows-task.ps1" }
if ((Get-ScheduledTask -TaskName $taskName).State -eq 'Running') {
    Write-Ok 'already running. After updating the code, restart it (the sound stops for a few seconds):'
    Write-Host "       Stop-ScheduledTask -TaskName '$taskName'; Start-ScheduledTask -TaskName '$taskName'"
} else {
    Start-ScheduledTask -TaskName $taskName
    Write-Ok 'started'
}
Write-Host "`nInstalled. Put the AirPods on and they connect in a few seconds. Log: $root\bridge.log" -ForegroundColor Green
