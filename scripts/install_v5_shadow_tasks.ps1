param([switch]$Install)

# Two isolated collection tasks. Neither task selects stocks or places orders.
# Never replaces an existing task; rollback removes only tasks created here.
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$python = (& python -c 'import sys; print(sys.executable)').Trim()
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { throw 'Python executable not found' }
$runner = Join-Path $PSScriptRoot 'v5_shadow_job.py'
if (-not (Test-Path -LiteralPath $runner -PathType Leaf)) { throw 'Shadow runner not found' }
$universeName = 'StockPickerV5ShadowUniverse'
$quotesName = 'StockPickerV5ShadowQuotes'
$names = @($universeName, $quotesName)
foreach ($name in $names) {
    if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) {
        throw "Task already exists; refusing to replace: $name"
    }
}
Write-Output "Universe at 14:25; quote snapshots at 14:20 and 14:49; Python: $python; root: $root"
if (-not $Install) { return }
$account = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$principal = New-ScheduledTaskPrincipal -UserId $account -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 4)
$universeAction = New-ScheduledTaskAction -Execute $python -Argument ('"{0}" universe' -f $runner) -WorkingDirectory $root
$quotesAction = New-ScheduledTaskAction -Execute $python -Argument ('"{0}" quotes' -f $runner) -WorkingDirectory $root
$created = @()
try {
    Register-ScheduledTask -TaskName $universeName -Action $universeAction -Principal $principal -Settings $settings `
        -Trigger (New-ScheduledTaskTrigger -Daily -At '14:25') | Out-Null
    $created += $universeName
    Register-ScheduledTask -TaskName $quotesName -Action $quotesAction -Principal $principal -Settings $settings `
        -Trigger @((New-ScheduledTaskTrigger -Daily -At '14:20'), (New-ScheduledTaskTrigger -Daily -At '14:49')) | Out-Null
    $created += $quotesName
} catch {
    foreach ($name in $created) { Unregister-ScheduledTask -TaskName $name -Confirm:$false }
    throw
}
Write-Output 'Installed two shadow data-collection tasks; no recommendation or order task was changed.'
