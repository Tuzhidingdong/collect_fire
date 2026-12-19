param(
    [int]$MaxScrolls = 8,
    [int]$Limit = 0
)

$ErrorActionPreference = 'Stop'
$RepoSource = 'C:\collect_fire'
$SharedData = 'C:\collect_fire_data'
$WorkRoot = 'C:\work'
$WorkData = Join-Path $WorkRoot 'data'
$SyncRoot = Join-Path $SharedData 'sandbox_sync'
$PythonExe = 'C:\Python312\python.exe'

function Sync-AtomicFile {
    param(
        [Parameter(Mandatory = $true)][string]$SourcePath,
        [Parameter(Mandatory = $true)][string]$DestinationPath
    )
    if (-not (Test-Path -LiteralPath $SourcePath -PathType Leaf)) {
        throw "Cannot sync missing file: $SourcePath"
    }
    $destinationDirectory = Split-Path -Parent $DestinationPath
    New-Item -ItemType Directory -Path $destinationDirectory -Force | Out-Null
    $temporaryPath = "$DestinationPath.tmp-$PID"
    if (Test-Path -LiteralPath $temporaryPath) {
        Remove-Item -LiteralPath $temporaryPath -Force
    }
    Copy-Item -LiteralPath $SourcePath -Destination $temporaryPath -Force
    try {
        if (Test-Path -LiteralPath $DestinationPath -PathType Leaf) {
            # ReplaceFile keeps the old destination intact until the new file is ready.
            [System.IO.File]::Replace($temporaryPath, $DestinationPath, $null)
        }
        else {
            [System.IO.File]::Move($temporaryPath, $DestinationPath)
        }
    }
    finally {
        if (Test-Path -LiteralPath $temporaryPath) {
            Remove-Item -LiteralPath $temporaryPath -Force
        }
    }
}

try {
    if (-not (Test-Path -LiteralPath $RepoSource -PathType Container)) {
        throw "Read-only repository mapping is unavailable: $RepoSource"
    }
    if (-not (Test-Path -LiteralPath $PythonExe -PathType Leaf)) {
        throw "Python 3.12 is unavailable at $PythonExe; run bootstrap_sandbox.ps1 first."
    }
    if ($MaxScrolls -lt 1) {
        throw '-MaxScrolls must be at least 1.'
    }

    New-Item -ItemType Directory -Path $WorkRoot, $WorkData, $SyncRoot -Force | Out-Null

    # The CLI resolves REPO_ROOT from its own file location and writes to REPO_ROOT\data.
    # Copy code to C:\work so its SQLite DB and resume state stay on the sandbox disk.
    & robocopy.exe $RepoSource $WorkRoot /MIR /R:2 /W:1 /XD '.git' 'data' '__pycache__' /XF '*.pyc' | Out-Host
    $copyExitCode = $LASTEXITCODE
    if ($copyExitCode -ge 8) {
        throw "Repository copy failed with robocopy exit code $copyExitCode"
    }

    $sourceAccounts = Join-Path $RepoSource 'data\accounts.csv'
    if (-not (Test-Path -LiteralPath $sourceAccounts -PathType Leaf)) {
        throw "Account whitelist is missing: $sourceAccounts"
    }
    Copy-Item -LiteralPath $sourceAccounts -Destination (Join-Path $WorkData 'accounts.csv') -Force

    # Import the latest sandbox_sync snapshot first; fall back to the original
    # data mapping on the first run. Do this only after the previous sandbox exits.
    $localDb = Join-Path $WorkData 'collectfire.sqlite3'
    $sharedDbCandidates = @(
        (Join-Path $SyncRoot 'collectfire.sqlite3'),
        (Join-Path $SharedData 'collectfire.sqlite3')
    )
    $sharedDb = $sharedDbCandidates | Where-Object {
        Test-Path -LiteralPath $_ -PathType Leaf
    } | Select-Object -First 1
    if ($sharedDb) {
        Copy-Item -LiteralPath $sharedDb -Destination $localDb -Force
    }

    $localState = Join-Path $WorkData 'profile_batch_state.json'
    $sharedStateCandidates = @(
        (Join-Path $SyncRoot 'profile_batch_state.json'),
        (Join-Path $SharedData 'profile_batch_state.json')
    )
    $sharedState = $sharedStateCandidates | Where-Object {
        Test-Path -LiteralPath $_ -PathType Leaf
    } | Select-Object -First 1
    if ($sharedState) {
        Copy-Item -LiteralPath $sharedState -Destination $localState -Force
    }

    $cli = Join-Path $WorkRoot '.agents\skills\collect-fire\scripts\collectfire_cli.py'
    if (-not (Test-Path -LiteralPath $cli -PathType Leaf)) {
        throw "collect_fire CLI was not copied to the sandbox work directory: $cli"
    }

    if (-not (Test-Path -LiteralPath $localDb -PathType Leaf)) {
        & $PythonExe $cli init-db --db $localDb
        if ($LASTEXITCODE -ne 0) {
            throw "Database initialization failed with exit code $LASTEXITCODE"
        }
    }

    $batchArgs = @($cli, 'profile-batch', '--resume', '--no-minimize', '--max-scrolls', "$MaxScrolls")
    if ($Limit -gt 0) {
        $batchArgs += @('--limit', "$Limit")
    }
    Write-Host 'Running profile-batch --resume against the sandbox-local C:\work\data database ...'
    Push-Location $WorkRoot
    try {
        & $PythonExe @batchArgs
        $batchExitCode = $LASTEXITCODE
    }
    finally {
        Pop-Location
    }

    # Ensure SQLite has checkpointed any WAL contents before copying the DB file.
    $checkpoint = 'import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); c.execute("PRAGMA wal_checkpoint(TRUNCATE)"); c.close()'
    & $PythonExe -c $checkpoint $localDb
    if ($LASTEXITCODE -ne 0) {
        throw "SQLite WAL checkpoint failed with exit code $LASTEXITCODE"
    }

    $exportDir = Join-Path $WorkData 'export'
    & $PythonExe $cli export-csv --db $localDb --out-dir $exportDir
    if ($LASTEXITCODE -ne 0) {
        throw "export-csv failed with exit code $LASTEXITCODE"
    }

    # Each file is staged beside its destination and replaced only after the copy completes.
    Sync-AtomicFile -SourcePath $localDb -DestinationPath (Join-Path $SyncRoot 'collectfire.sqlite3')
    if (Test-Path -LiteralPath $localState -PathType Leaf) {
        Sync-AtomicFile -SourcePath $localState -DestinationPath (Join-Path $SyncRoot 'profile_batch_state.json')
    }
    Sync-AtomicFile -SourcePath (Join-Path $exportDir 'articles.csv') -DestinationPath (Join-Path $SyncRoot 'articles.csv')
    Sync-AtomicFile -SourcePath (Join-Path $exportDir 'metrics.csv') -DestinationPath (Join-Path $SyncRoot 'metrics.csv')

    Write-Host "Sandbox data and exports atomically synchronized to $SyncRoot"
    if ($batchExitCode -ne 0) {
        Write-Warning "profile-batch returned exit code $batchExitCode; partial results and resume state were synchronized."
    }
    exit $batchExitCode
}
catch {
    Write-Warning ("Sandbox run failed: " + $_.Exception.Message)
    exit 1
}
