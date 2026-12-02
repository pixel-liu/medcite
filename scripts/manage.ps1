param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('Start', 'Stop', 'Status')]
    [string]$Action,
    [ValidateRange(1024, 65535)]
    [int]$Port = 8000,
    [switch]$NoBrowser,
    [ValidateRange(5, 120)]
    [int]$TimeoutSeconds = 30
)

# Windows PowerShell 5.1 compatible. All paths are relative to this script,
# not the folder from which a launcher was double-clicked.
$ErrorActionPreference = 'Stop'
$projectRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..')).TrimEnd('\')
$pythonPath = Join-Path $projectRoot '.venv\Scripts\python.exe'
$runtimePath = Join-Path $projectRoot '.runtime'
$statePath = Join-Path $runtimePath "server-$Port.json"
$outputPath = Join-Path $runtimePath "server-$Port.out.log"
$errorPath = Join-Path $runtimePath "server-$Port.err.log"
$siteUrl = "http://127.0.0.1:$Port/"

function Get-ProjectServers {
    param([switch]$AllPorts)
    # Never terminate an arbitrary Python process or a process merely because
    # it listens on our port. The project's own virtualenv and uvicorn command
    # must both match. This also recognizes manually started project servers.
    $escapedPython = [regex]::Escape($pythonPath)
    $processes = @(Get-CimInstance Win32_Process -Filter "Name = 'python.exe' OR Name = 'pythonw.exe'")
    foreach ($item in $processes) {
        $command = [string]$item.CommandLine
        $executable = [string]$item.ExecutablePath
        $isProjectPython = ($executable -ieq $pythonPath) -or
            ($command -imatch ('^\s*"?' + $escapedPython + '"?\s'))
        if (-not $isProjectPython -or $command -notmatch '(?i)\s-m\s+uvicorn\s+app\.main:app(?:\s|$)') {
            continue
        }
        $portArgument = [regex]::Match($command, '(?i)(?:^|\s)--port(?:=|\s+)(\d+)(?=\s|$)')
        $serverPort = 8000
        if ($portArgument.Success) { $serverPort = [int]$portArgument.Groups[1].Value }
        if ($AllPorts -or $serverPort -eq $Port) { $item }
    }
}

function Get-ProjectWorkers {
    $escapedPython = [regex]::Escape($pythonPath)
    $processes = @(Get-CimInstance Win32_Process -Filter "Name = 'python.exe' OR Name = 'pythonw.exe'")
    foreach ($item in $processes) {
        $command = [string]$item.CommandLine
        $isProjectPython = ([string]$item.ExecutablePath -ieq $pythonPath) -or ($command -imatch ('^\s*"?' + $escapedPython + '"?\s'))
        if ($isProjectPython -and $command -match '(?i)\s-m\s+app\.worker\s+--managed(?:\s|$)') { $item }
    }
}

function Ensure-ProjectWorker {
    $workers = @(Get-ProjectWorkers)
    if ($workers.Count -gt 0) { Write-Host '[WORKER RUNNING] Independent background worker is present.'; return }
    [void][IO.Directory]::CreateDirectory($runtimePath)
    $startedWorker = Start-Process -FilePath $pythonPath -ArgumentList @('-m','app.worker','--managed') -WorkingDirectory $projectRoot -WindowStyle Hidden -RedirectStandardOutput (Join-Path $runtimePath 'worker.out.log') -RedirectStandardError (Join-Path $runtimePath 'worker.err.log') -PassThru
    $workerDeadline = [DateTime]::UtcNow.AddSeconds($TimeoutSeconds)
    do {
        Start-Sleep -Milliseconds 500
        $startedWorker.Refresh()
        if ($startedWorker.HasExited) { throw 'Background worker exited. See .runtime/worker.err.log.' }
        & $pythonPath -m app.worker --check | Out-Host
        if ($LASTEXITCODE -eq 0) { Write-Host '[WORKER READY] Background tasks run independently.'; return }
    } while ([DateTime]::UtcNow -lt $workerDeadline)
    throw 'Worker startup timed out. Inspect .runtime/worker.err.log.'
}

function Test-ServerHealthy {
    try {
        $result = Invoke-RestMethod -Uri ($siteUrl + 'health') -TimeoutSec 2 -ErrorAction Stop
        return ($result.status -eq 'ok')
    }
    catch { return $false }
}

function Test-PortInUse {
    $endpoints = [Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners()
    return @($endpoints | Where-Object { $_.Port -eq $Port }).Count -gt 0
}

function Save-ServerState($server) {
    [void][IO.Directory]::CreateDirectory($runtimePath)
    $record = [ordered]@{
        project_root = $projectRoot
        process_id = [int]$server.ProcessId
        created_at = $server.CreationDate.ToUniversalTime().ToString('o')
        port = $Port
        url = $siteUrl
        stdout_log = $outputPath
        stderr_log = $errorPath
    }
    $record | ConvertTo-Json | Set-Content -LiteralPath $statePath -Encoding UTF8
}

function Stop-VerifiedServers($servers) {
    # Prefer the root over its matching children. /T also ends the uvicorn
    # reloader and its worker, so saving code cannot restart a stopped server.
    $identifiers = @($servers | ForEach-Object { [int]$_.ProcessId })
    foreach ($server in $servers) {
        if ($identifiers -contains [int]$server.ParentProcessId) { continue }
        $current = Get-CimInstance Win32_Process -Filter "ProcessId = $($server.ProcessId)"
        if (-not $current) { continue }
        if ($current.CreationDate -ne $server.CreationDate -or $current.CommandLine -ne $server.CommandLine) {
            throw 'Process identity changed. Nothing was stopped; please retry.'
        }
        & "$env:SystemRoot\System32\taskkill.exe" /PID ([int]$server.ProcessId) /T /F | Out-Host
        if ($LASTEXITCODE -ne 0) {
            $remaining = Get-CimInstance Win32_Process -Filter "ProcessId = $($server.ProcessId)"
            if ($remaining) { throw "Unable to stop project process $($server.ProcessId)." }
        }
    }
}

function Open-Website {
    if (-not $NoBrowser) {
        try { Start-Process -FilePath $siteUrl }
        catch { Write-Warning "The browser could not open automatically. Open $siteUrl manually." }
    }
}

$hasher = [Security.Cryptography.SHA256]::Create()
try { $rootHash = [BitConverter]::ToString($hasher.ComputeHash([Text.Encoding]::UTF8.GetBytes($projectRoot.ToLowerInvariant()))).Replace('-', '').Substring(0, 20) }
finally { $hasher.Dispose() }
$mutex = New-Object Threading.Mutex($false, "Local\KnowledgeWorkspace-$rootHash")
$lockHeld = $false
$exitCode = 0
try {
    try { $lockHeld = $mutex.WaitOne(15000) }
    catch [Threading.AbandonedMutexException] { $lockHeld = $true }
    if (-not $lockHeld) { throw 'Another start/stop operation is running. Please retry shortly.' }

    $servers = @(Get-ProjectServers)
    if ($Action -eq 'Status') {
        $workers = @(Get-ProjectWorkers)
        Write-Host "Managed worker processes: $($workers.Count)"
        if ($servers.Count -gt 0) {
            if (Test-ServerHealthy) { Write-Host "[RUNNING] $siteUrl" -ForegroundColor Green }
            else { Write-Host '[STARTING OR UNHEALTHY] A project server process exists.' -ForegroundColor Yellow }
            $servers | ForEach-Object { Write-Host "Process: $($_.ProcessId)" }
        }
        elseif (Test-PortInUse) { Write-Host "[PORT IN USE] Port $Port is occupied; no verified project server was found." -ForegroundColor Yellow }
        else { Write-Host '[STOPPED] The project is not running.' }
    }
    elseif ($Action -eq 'Stop') {
        if ($servers.Count -eq 0) {
            Write-Host '[STOPPED] No matching project server is running.'
            if (Test-PortInUse) { Write-Warning "Port $Port is still in use by an unverified process. It has not been stopped." }
        }
        else {
            Stop-VerifiedServers $servers
            Write-Host '[OK] Project stopped, including its reload worker.' -ForegroundColor Green
        }
        if (Test-Path -LiteralPath $statePath -PathType Leaf) { Remove-Item -LiteralPath $statePath }
        if (@(Get-ProjectServers -AllPorts).Count -eq 0) {
            $workers = @(Get-ProjectWorkers)
            if ($workers.Count -gt 0) { Stop-VerifiedServers $workers; Write-Host '[OK] Managed background worker stopped.' }
        }
    }
    else {
        if ($servers.Count -gt 0) {
            if (-not (Test-ServerHealthy)) { throw 'A project server exists but is not ready. Run stop.bat, then try start.bat again.' }
            Save-ServerState $servers[0]
            Write-Host "[ALREADY RUNNING] $siteUrl" -ForegroundColor Green
            Ensure-ProjectWorker
            Open-Website
        }
        else {
            if (Test-PortInUse) { throw "Port $Port is occupied by another or unverified process. Nothing was stopped. Close that service or use -Port with this script." }
            if (-not (Test-Path -LiteralPath $pythonPath -PathType Leaf)) {
                throw 'Missing .venv\Scripts\python.exe. Follow the installation steps in README.md first.'
            }
            if (-not (Test-Path -LiteralPath (Join-Path $projectRoot 'app\main.py') -PathType Leaf)) { throw 'The app\main.py entry point is missing.' }
            [void][IO.Directory]::CreateDirectory($runtimePath)
            Write-Host "Starting project at $siteUrl ..."
            $arguments = @('-m', 'uvicorn', 'app.main:app', '--reload', '--host', '127.0.0.1', '--port', [string]$Port)
            $started = Start-Process -FilePath $pythonPath -ArgumentList $arguments -WorkingDirectory $projectRoot -WindowStyle Hidden -RedirectStandardOutput $outputPath -RedirectStandardError $errorPath -PassThru
            $deadline = [DateTime]::UtcNow.AddSeconds($TimeoutSeconds)
            $ready = $false
            do {
                $started.Refresh()
                if ($started.HasExited) { break }
                if (Test-ServerHealthy) { $ready = $true; break }
                Start-Sleep -Milliseconds 350
            } while ([DateTime]::UtcNow -lt $deadline)
            $servers = @(Get-ProjectServers)
            if (-not $ready -or $servers.Count -eq 0) {
                if ($servers.Count -gt 0) { Stop-VerifiedServers $servers }
                if (Test-Path -LiteralPath $errorPath) { Get-Content -LiteralPath $errorPath -Tail 12 | Out-Host }
                throw "Startup failed or timed out. See logs in $runtimePath. Check the virtualenv dependencies and port $Port."
            }
            Save-ServerState $servers[0]
            Write-Host "[OK] Project started: $siteUrl" -ForegroundColor Green
            Write-Host "Logs: $runtimePath"
            Write-Host 'Use stop.bat to stop this project.'
            Ensure-ProjectWorker
            Open-Website
        }
    }
}
catch {
    Write-Host "[ERROR] $($_.Exception.Message)" -ForegroundColor Red
    $exitCode = 1
}
finally {
    if ($lockHeld) { $mutex.ReleaseMutex() }
    $mutex.Dispose()
}
exit $exitCode
