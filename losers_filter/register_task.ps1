# Registers the nightly Windows scheduled task. Re-run with -Time to change the hour.
# Remove it with: Unregister-ScheduledTask -TaskName LosersFilter -Confirm:$false
param(
    [string]$Time = "23:30",
    [string]$TaskName = "LosersFilter",
    [string]$ConfigFile = "config.json"
)

$ErrorActionPreference = "Stop"

$python = (Get-Command python).Source
$pythonw = Join-Path (Split-Path $python) "pythonw.exe"
$script = Join-Path $PSScriptRoot "losers_filter.py"

$config = Join-Path $PSScriptRoot $ConfigFile

$action = New-ScheduledTaskAction -Execute $pythonw -Argument "`"$script`" --config `"$config`"" -WorkingDirectory $PSScriptRoot
$trigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday, Tuesday, Wednesday, Thursday, Friday -At $Time
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours 1)

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Description "Nightly stock losers scan and email ($ConfigFile)" -Force | Out-Null
Write-Output "Registered $TaskName, Monday to Friday at $Time"
