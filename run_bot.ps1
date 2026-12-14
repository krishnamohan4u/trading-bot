$ErrorActionPreference = "Continue"

# Starts the Turtle bot (python -m app.run) and restarts it if it exits,
# e.g. after the Telegram listener dies on a network outage.
# Create a file named STOP in the project folder to stop it.

$Project = Join-Path $HOME "trading-bot"
$Python = Join-Path $Project ".venv\Scripts\python.exe"
$LogDir = Join-Path $Project "logs"
$StopFile = Join-Path $Project "STOP"
$runLog = Join-Path $LogDir "bot_launcher.log"

New-Item -ItemType Directory -Path $LogDir -Force | Out-Null
Set-Location $Project

function Write-Launch($msg) {
    "[$(Get-Date -Format s)] $msg" | Out-File -FilePath $runLog -Append -Encoding utf8
}

if (-not (Test-Path $Python)) { Write-Launch "ERROR: Python not found: $Python"; exit 1 }

while ($true) {
    if (Test-Path $StopFile) { Write-Launch "STOP file present. Not starting bot."; exit 0 }
    Write-Launch "Starting bot (python -m app.run)."
    & $Python -m app.run *>&1 | Out-File -FilePath $runLog -Append -Encoding utf8
    Write-Launch "Bot exited with code $LASTEXITCODE. Restarting in 60 s."
    Start-Sleep -Seconds 60
}
