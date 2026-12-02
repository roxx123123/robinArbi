# Run from an elevated Windows PowerShell. Does not start the task automatically.
#Requires -RunAsAdministrator
[CmdletBinding()]
param([string]$TaskName = 'RobinArbi-Monitor', [switch]$Commands)
$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
$Python = Join-Path $Root '.venv\Scripts\python.exe'
$WorkerArgs = '-X utf8 -u -m funding_arbi.server --telegram'
if ($Commands) {
    if ($TaskName -eq 'RobinArbi-Monitor') { $TaskName = 'RobinArbi-Commands' }
    $Python = Join-Path $Root '.venv-execution\Scripts\python.exe'
    $WorkerArgs = '-X utf8 -u -m funding_arbi.server --command-worker'
}
if (!(Test-Path $Python)) { throw 'Create .venv first: py -3 -m venv .venv' }
if (!(Test-Path (Join-Path $Root '.env'))) { throw 'Configure the project .env first.' }
if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
    throw "Task already exists: $TaskName. Stop and unregister it before reinstalling."
}
$Action = New-ScheduledTaskAction -Execute $Python -Argument $WorkerArgs -WorkingDirectory $Root
$Trigger = New-ScheduledTaskTrigger -AtStartup
$Settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$Principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount
Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Settings $Settings -Principal $Principal -Description 'Read-only spot monitoring; UTF-8 rotating logs in data/logs' | Out-Null
Write-Host "Installed $TaskName. Start with: Start-ScheduledTask -TaskName '$TaskName'"
