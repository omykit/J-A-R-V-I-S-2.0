param(
    [string]$OutDir = (Join-Path $PSScriptRoot "..\logs")
)

# Run this BEFORE `docker compose down`. Compose logs live inside each
# container and are gone once the container is removed -- that is how the
# 2026-08-31 AI-service outage lost its own diagnostic evidence.

$ErrorActionPreference = "Stop"

if (-not (Test-Path $OutDir)) {
    New-Item -ItemType Directory -Path $OutDir | Out-Null
}

$timestamp = Get-Date -Format "yyyy-MM-dd_HHmmss"
$outFile = Join-Path $OutDir "$timestamp.log"

$repoRoot = Resolve-Path (Join-Path $PSScriptRoot "..")
Push-Location $repoRoot
try {
    docker compose logs --no-color --timestamps *> $outFile
}
finally {
    Pop-Location
}

Write-Output "Logs captured to $outFile"
