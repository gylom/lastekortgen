# Run once from elevated Windows PowerShell 5.1. No IIS or DNS changes.
#Requires -RunAsAdministrator
$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
$root = Split-Path -Parent $repo
$python = Join-Path $root '.venv\Scripts\python.exe'
$private = Join-Path $root 'private'
$script = Join-Path $repo 'app.py'
$name = 'Lastekort'
if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) {
    throw 'A task named Lastekort already exists. No task was changed.'
}
if (Get-NetTCPConnection -State Listen -LocalPort 8765 -ErrorAction SilentlyContinue) {
    throw 'Port 8765 is already in use. Stop any manual test instance first.'
}
foreach ($item in @($python, $script, "$private\admin.json", "$private\profile.json", "$private\resources\mal.xlsx")) {
    if (-not (Test-Path -LiteralPath $item -PathType Leaf)) { throw "Missing $item" }
}
Push-Location -LiteralPath $repo
try {
    & $python -B -c "import fastapi, uvicorn, multipart, pymupdf, psutil, PIL, openpyxl, lxml.etree, settings"
    if ($LASTEXITCODE -ne 0) { throw 'Check the virtual environment and private files.' }
} finally { Pop-Location }

foreach ($subdir in @('data','logs','temp')) {
    $dir = Join-Path $private $subdir
    if (-not (Test-Path -LiteralPath $dir)) { New-Item -ItemType Directory -Path $dir | Out-Null }
    & icacls.exe $dir /grant:r '*S-1-5-19:(OI)(CI)M'
    if ($LASTEXITCODE -ne 0) { throw "Failed to set permissions on $dir" }
}
$account = ([System.Security.Principal.SecurityIdentifier]'S-1-5-19').Translate([System.Security.Principal.NTAccount]).Value
$principal = New-ScheduledTaskPrincipal -UserId $account -LogonType ServiceAccount
$run = New-ScheduledTaskAction -Execute $python -Argument ('-B "' + $script + '"') -WorkingDirectory $repo
$trigger = New-ScheduledTaskTrigger -AtStartup
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -StartWhenAvailable -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName $name -Action $run -Trigger $trigger -Settings $settings -Principal $principal | Out-Null
Start-ScheduledTask -TaskName $name
for ($n = 0; $n -lt 30; $n++) {
    Start-Sleep -Seconds 1
    try {
        $health = Invoke-RestMethod -Uri 'http://127.0.0.1:8765/health' -TimeoutSec 2
        if ($health.status -eq 'ok' -and $health.ocr) {
            Write-Host "Lastekort $($health.version) is running. OCR is available."
            return
        }
    } catch { }
}
throw "The task was registered but did not pass the health check. See $private\logs and Task Scheduler."
