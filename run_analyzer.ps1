$ErrorActionPreference = "Stop"

$Project = Join-Path $HOME "trading-bot"
$Python = Join-Path $Project ".venv\Scripts\python.exe"
$Analyzer = Join-Path $Project "analyze_watchlist.py"
$LogDir = Join-Path $Project "logs"
$StopFile = Join-Path $Project "STOP"

New-Item -ItemType Directory -Path $LogDir -Force | Out-Null

$timestamp = Get-Date -Format "yyyy-MM-dd_HH-mm-ss"
$runLog = Join-Path $LogDir "scheduled_run_$timestamp.log"

if (Test-Path $StopFile) {
    "[$(Get-Date -Format s)] STOP file present. Scheduled scan skipped." |
        Tee-Object -FilePath $runLog -Append
    exit 0
}

if (-not (Test-Path $Python)) {
    "[$(Get-Date -Format s)] ERROR: Python executable not found: $Python" |
        Tee-Object -FilePath $runLog -Append
    exit 1
}

if (-not (Test-Path $Analyzer)) {
    "[$(Get-Date -Format s)] ERROR: Analyzer not found: $Analyzer" |
        Tee-Object -FilePath $runLog -Append
    exit 1
}

Set-Location $Project

"[$(Get-Date -Format s)] Starting paper analysis-only scan." |
    Tee-Object -FilePath $runLog -Append

& $Python $Analyzer *>&1 |
    Tee-Object -FilePath $runLog -Append

$exitCode = $LASTEXITCODE

"[$(Get-Date -Format s)] Finished with exit code $exitCode." |
    Tee-Object -FilePath $runLog -Append

exit $exitCode
