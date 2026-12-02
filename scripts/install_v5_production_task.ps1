param(
    [switch]$Install,
    [switch]$Uninstall
)

# Installs only the local recommendation/report generator. It does not place
# orders or send messages. The exact task name makes rollback deterministic.
$ErrorActionPreference = 'Stop'
if ($Install -and $Uninstall) { throw 'Choose either -Install or -Uninstall' }
$root = Split-Path -Parent $PSScriptRoot
$python = (& python -c 'import sys; print(sys.executable)').Trim()
$runner = Join-Path $PSScriptRoot 'run_v5_production.py'
$taskName = 'StockPickerV5Production'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { throw 'Python executable not found' }
if (-not (Test-Path -LiteralPath $runner -PathType Leaf)) { throw 'Production runner not found' }
$existing = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue

if ($Uninstall) {
    if (-not $existing) { Write-Output 'Task is not installed.'; return }
    $actions = @($existing.Actions)
    if ($actions.Count -ne 1 -or $actions[0].Execute -ne $python -or
        $actions[0].Arguments -notlike '*run_v5_production.py*') {
        throw 'Existing task does not match this installer; refusing to remove it'
    }
    Unregister-ScheduledTask -TaskName $taskName -Confirm:$false
    Write-Output "Removed $taskName. Existing reports and receipts were preserved."
    return
}

if ($existing) { throw "Task already exists; refusing to replace: $taskName" }
Write-Output "Task: $taskName; daily 14:50; start-when-available; Python: $python; root: $root"
if (-not $Install) { return }

$account = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$principal = New-ScheduledTaskPrincipal -UserId $account -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -StartWhenAvailable `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 35) -RestartCount 2 `
    -RestartInterval (New-TimeSpan -Minutes 2) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$action = New-ScheduledTaskAction -Execute $python `
    -Argument ('-u "{0}" --trigger windows_task --timeout-seconds 1800' -f $runner) `
    -WorkingDirectory $root
$trigger = New-ScheduledTaskTrigger -Daily -At '14:50'
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger `
    -Principal $principal -Settings $settings -Description 'V5 local tail-session recommendation/report generator; no orders or messaging.' | Out-Null
Write-Output "Installed $taskName. Roll back with: powershell -File `"$PSCommandPath`" -Uninstall"
