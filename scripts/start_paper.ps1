# Runs one paper account and restarts it after a crash or reboot. State is in data\paper\<Symbol>.
# Usage: powershell -ExecutionPolicy Bypass -File scripts\start_paper.ps1 BTCUSDT 8000
param(
    [Parameter(Mandatory)][string]$Symbol,
    [int]$MetricsPort = 8000,
    [double]$Capital = 10000
)
$root = Split-Path $PSScriptRoot -Parent
Set-Location $root
while ($true) {
    & "$root\venv\Scripts\python.exe" scripts\run_paper_trading.py --symbols $Symbol --capital $Capital --metrics-port $MetricsPort --quiet
    Write-Host "$(Get-Date -Format s) $Symbol stopped (exit $LASTEXITCODE). Restarting in 10s, Ctrl+C to end."
    Start-Sleep 10
}
