param(
    [switch]$Install,
    [switch]$Uninstall
)

# Current-user fallback when Task Scheduler registration is blocked. It starts
# a hidden single-instance Python daemon at login. No orders or messages.
$ErrorActionPreference = 'Stop'
if ($Install -and $Uninstall) { throw 'Choose either -Install or -Uninstall' }
$root = Split-Path -Parent $PSScriptRoot
$pythonw = (& python -c "import pathlib,sys; print(pathlib.Path(sys.executable).with_name('pythonw.exe'))").Trim()
$daemon = Join-Path $PSScriptRoot 'run_v5_scheduler_daemon.py'
$runKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
$valueName = 'StockPickerV5Scheduler'
$command = ('"{0}" "{1}"' -f $pythonw,$daemon)
if (-not (Test-Path -LiteralPath $pythonw -PathType Leaf)) { throw 'pythonw.exe not found' }
if (-not (Test-Path -LiteralPath $daemon -PathType Leaf)) { throw 'Scheduler daemon not found' }
$current = (Get-ItemProperty -Path $runKey -Name $valueName -ErrorAction SilentlyContinue).$valueName

if ($Uninstall) {
    if ($current -and $current -ne $command) {
        throw 'Existing login entry does not match this installer; refusing to remove it'
    }
    if ($current) { Remove-ItemProperty -Path $runKey -Name $valueName }
    $escaped = [regex]::Escape($daemon)
    Get-CimInstance Win32_Process -Filter "Name = 'pythonw.exe'" |
        Where-Object { $_.CommandLine -match $escaped } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
    Write-Output 'Removed the V5 user-session scheduler. Reports and receipts were preserved.'
    return
}

if ($current) { throw "Login entry already exists; refusing to replace: $valueName" }
Write-Output "Login scheduler: $valueName; command: $command"
if (-not $Install) { return }
Set-ItemProperty -Path $runKey -Name $valueName -Value $command -Type String
Start-Process -FilePath $pythonw -ArgumentList @($daemon) -WorkingDirectory $root -WindowStyle Hidden
Write-Output "Installed and started $valueName. Roll back with: powershell -File `"$PSCommandPath`" -Uninstall"
