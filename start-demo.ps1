[CmdletBinding()]
param(
    [Parameter(Position = 0)]
    [ValidateSet('run', 'start', 'stop', 'restart', 'status', 'check',
                 'db-start', 'db-status', 'db-init', 'db-backfill', 'db-import', 'db-cache-import')]
    [string]$Action = 'run',
    [switch]$BuildEngine,
    [ValidateSet('Debug', 'Release')][string]$EngineConfiguration = 'Debug',
    [string]$LocalNetworkPath,
    [ValidateRange(1024, 65535)][int]$BackendPort = 8000,
    [ValidateRange(1024, 65535)][int]$FrontendPort = 5173,
    [ValidateRange(1024, 65535)][int]$EditorPort = 5174,
    [ValidateSet('external', 'docker', 'service')][string]$MySqlMode,
    [string]$MySqlService,
    [string]$MySqlEnvFile = '.env.mysql',
    [ValidatePattern('^[a-z0-9][a-z0-9_-]*$')][string]$MySqlProject = 'vct-mysql',
    [ValidateRange(1, 300)][int]$DatabaseTimeoutSeconds = 60,
    [string]$RegionDirectory,
    [string]$CacheJsonDirectory,
    [string]$LegacySqlitePath
)

$ErrorActionPreference = 'Stop'
$repoRoot = [System.IO.Path]::GetFullPath((Split-Path -Parent $PSCommandPath))
$frontendDir = Join-Path $repoRoot 'frontend'
$python = Join-Path $repoRoot '.venv/Scripts/python.exe'
$databaseHelper = Join-Path $repoRoot 'backend/scripts/demo_database.py'
$logDir = Join-Path $repoRoot 'data/cache'
# Retain the original state location so restart can stop version-1 services.
# The editor port can change on restart without losing the old process records.
$statePath = Join-Path $logDir "demo-service-$BackendPort-$FrontendPort.json"
$apiUrl = "http://127.0.0.1:$BackendPort"
$frontendUrl = "http://127.0.0.1:$FrontendPort"
$editorUrl = "http://127.0.0.1:$EditorPort"
$ownedProcesses = @()
$ownedSessionId = $null
$environmentBackup = @{}
$exitCode = 0
$lockHeld = $false
$keepServices = $false

function Get-FullRepoPath([string]$path) {
    if (-not [System.IO.Path]::IsPathRooted($path)) { $path = Join-Path $repoRoot $path }
    return [System.IO.Path]::GetFullPath($path)
}

function Get-TextHash([string]$value) {
    $hash = [System.Security.Cryptography.SHA256]::Create()
    try {
        return [System.BitConverter]::ToString(
            $hash.ComputeHash([System.Text.Encoding]::UTF8.GetBytes($value))).Replace('-', '')
    } finally { $hash.Dispose() }
}

function Set-LaunchEnvironment([string]$name, [string]$value) {
    if (-not $environmentBackup.ContainsKey($name)) {
        $environmentBackup[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
    }
    [Environment]::SetEnvironmentVariable($name, $value, 'Process')
}

function Test-PortOpen([int]$port) {
    $client = New-Object System.Net.Sockets.TcpClient
    try { $client.Connect('127.0.0.1', $port); return $true }
    catch { return $false }
    finally { $client.Dispose() }
}

function Invoke-ApiJson([string]$uri, [string]$method = 'Get', $body = $null) {
    $options = @{ Uri = $uri; Method = $method; TimeoutSec = 5; ErrorAction = 'Stop' }
    if ($null -ne $body) {
        $options.ContentType = 'application/json; charset=utf-8'
        $options.Body = [System.Text.Encoding]::UTF8.GetBytes(
            ($body | ConvertTo-Json -Depth 12 -Compress))
    }
    try {
        # FastAPI JSON uses UTF-8, including when Content-Type has no charset.
        # Windows PowerShell 5.1 otherwise decodes Chinese errors as ANSI.
        $response = Invoke-WebRequest @options -UseBasicParsing
        $response.RawContentStream.Position = 0
        $reader = [System.IO.StreamReader]::new($response.RawContentStream, [System.Text.Encoding]::UTF8, $true)
        try { return ($reader.ReadToEnd() | ConvertFrom-Json) }
        finally { $reader.Dispose() }
    }
    catch {
        $detail = $_.ErrorDetails.Message
        if (-not $detail) { $detail = $_.Exception.Message }
        throw "API request failed ($uri): $detail"
    }
}

function Test-ApiReady {
    try {
        $health = Invoke-ApiJson "$apiUrl/api/v1/health"
        if ($health.status -ne 'ok') { return $false }
        $region = Invoke-ApiJson "$apiUrl/api/v1/region"
        return $region.id -eq $regionConfiguration.regionId -and
            $region.revision -eq $regionConfiguration.regionRevision -and
            $region.packageVersionId -eq $regionConfiguration.packageVersionId
    }
    catch { return $false }
}

function Test-FrontendReady {
    try {
        $response = Invoke-WebRequest -Uri "$frontendUrl/" -UseBasicParsing -TimeoutSec 2
        return $response.StatusCode -eq 200 -and $response.Content.Contains('/src/entry.js')
    } catch { return $false }
}

function Test-EditorReady {
    try {
        $response = Invoke-WebRequest -Uri "$editorUrl/" -UseBasicParsing -TimeoutSec 2
        return $response.StatusCode -eq 200 -and $response.Content.Contains('/src/editorEntry.js')
    } catch { return $false }
}

function Get-ProcessRecord($process, [string]$role, [switch]$Primary, [string]$Executable) {
    $process.Refresh()
    return [pscustomobject]@{
        id = $process.Id
        startTicks = $process.StartTime.ToUniversalTime().Ticks.ToString()
        # MainModule/Path can briefly be unavailable immediately after Start-Process.
        executable = if ($Executable) { $Executable } else { $process.Path }
        role = $role
        primary = [bool]$Primary
    }
}

function Get-MatchingProcess($record) {
    $process = Get-Process -Id ([int]$record.id) -ErrorAction SilentlyContinue
    if ($null -eq $process) { return $null }
    try {
        if ($process.StartTime.ToUniversalTime().Ticks.ToString() -ne $record.startTicks -or
            $process.Path -ne $record.executable) { return $null }
        return $process
    } catch { return $null }
}

function Read-ServiceState {
    if (-not (Test-Path -LiteralPath $statePath -PathType Leaf)) { return $null }
    $state = Get-Content -LiteralPath $statePath -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($state.version -notin @(1, 2, 3) -or $state.repoRoot -ne $repoRoot -or
        $state.backendPort -ne $BackendPort -or $state.frontendPort -ne $FrontendPort) {
        throw "Invalid launcher state: $statePath. No process was stopped."
    }
    return $state
}

function Save-ServiceState($state) {
    $temporary = "$statePath.pending"
    [System.IO.File]::WriteAllText($temporary,
        ($state | ConvertTo-Json -Depth 8), (New-Object System.Text.UTF8Encoding($false)))
    Move-Item -LiteralPath $temporary -Destination $statePath -Force
}

function Get-DescendantRecords($record, $snapshot) {
    $parent = Get-MatchingProcess $record
    if ($null -eq $parent) { return }
    foreach ($child in @($snapshot | Where-Object { $_.ParentProcessId -eq $parent.Id })) {
        $childProcess = Get-Process -Id ([int]$child.ProcessId) -ErrorAction SilentlyContinue
        if ($null -eq $childProcess) { continue }
        try {
            if ($childProcess.StartTime.ToUniversalTime() -lt $parent.StartTime.ToUniversalTime()) { continue }
            # A transient child's PID may have been reused after the CIM snapshot.
            if (-not $child.CreationDate -or [Math]::Abs(
                ($childProcess.StartTime.ToUniversalTime() - $child.CreationDate.ToUniversalTime()).TotalMilliseconds) -gt 1) {
                continue
            }
            $childRecord = Get-ProcessRecord $childProcess $record.role
        } catch { continue }
        Get-DescendantRecords $childRecord $snapshot
        $childRecord
    }
}

function Stop-TrackedProcesses($records) {
    # Capture descendants first: Windows venv python.exe can own a second Python process.
    $snapshot = @(Get-CimInstance Win32_Process -ErrorAction Stop)
    $targets = @()
    foreach ($record in @($records)) {
        $targets += @(Get-DescendantRecords $record $snapshot)
        $targets += $record
    }
    $seen = @{}
    foreach ($record in $targets) {
        $key = "$($record.id):$($record.startTicks)"
        if ($seen.ContainsKey($key)) { continue }
        $seen[$key] = $true
        $process = Get-MatchingProcess $record
        if ($null -eq $process) { continue }
        try { Stop-Process -InputObject $process -ErrorAction Stop }
        catch {
            if ($null -ne (Get-MatchingProcess $record)) { throw }
        }
    }
}

function Stop-Service {
    $state = Read-ServiceState
    if ($null -eq $state) {
        Write-Host 'No service owned by this launcher. Existing services were left untouched.'
        return
    }
    Stop-TrackedProcesses $state.processes
    Remove-Item -LiteralPath $statePath -Force
    Write-Host 'Stopped only the application processes recorded by this launcher. MySQL remains running.'
}

function Get-ConfigurationFingerprint([string]$localPath, [string]$syntheticPath,
                                      [string[]]$regionFiles) {
    $files = @(
        Get-Item -LiteralPath $PSCommandPath, $databaseHelper
        foreach ($path in @($localPath, $syntheticPath) + @($regionFiles)) {
            if ($path) { Get-Item -LiteralPath $path }
        }
        foreach ($path in @((Join-Path $repoRoot '.env'), (Join-Path $repoRoot 'backend/.env'))) {
            if (Test-Path -LiteralPath $path -PathType Leaf) { Get-Item -LiteralPath $path }
        }
        Get-ChildItem -LiteralPath (Join-Path $repoRoot 'backend/app') -File -Filter '*.py'
        Get-ChildItem -LiteralPath (Join-Path $repoRoot 'cpp-engine/src') -File -Filter '*.cpp'
        Get-ChildItem -LiteralPath (Join-Path $repoRoot 'cpp-engine/include') -Recurse -File
        Get-Item -LiteralPath (Join-Path $repoRoot 'cpp-engine/CMakeLists.txt'),
            (Join-Path $frontendDir 'vite.config.js'), (Join-Path $frontendDir 'scripts/demo-vite.mjs'),
            (Join-Path $repoRoot 'backend/scripts/demo_preflight.py')
    )
    $description = $files | Sort-Object FullName -Unique | ForEach-Object {
        "$($_.FullName)|$($_.Length)|$($_.LastWriteTimeUtc.Ticks)"
    }
    return Get-TextHash (($description -join ";") + "|local=$localPath|synthetic=$syntheticPath" +
        "|version=$($regionConfiguration.packageVersionId)|editor=$($regionConfiguration.editorEnabled)" +
        "|database=$($databaseConfiguration.mode)|storage=$($databaseConfiguration.storageBackend)" +
        "|provider=$($databaseConfiguration.providerCacheBackend)|dbhost=$($databaseConfiguration.host):$($databaseConfiguration.port)")
}

function Invoke-DatabaseHelper([string[]]$Arguments) {
    $output = & $python -B $databaseHelper @Arguments
    if ($LASTEXITCODE -ne 0) {
        # status distinguishes a failed connection from connected-but-not-ready.
        if ($output) { $output | ConvertFrom-Json | Format-List | Out-Host }
        throw 'Database preparation failed; see the preceding diagnostic.'
    }
    return ($output | ConvertFrom-Json)
}

function Start-DemoDatabase {
    switch ($databaseConfiguration.mode) {
        'docker' {
            $docker = Get-Command docker -ErrorAction SilentlyContinue
            if (-not $docker) { throw 'Docker is unavailable. Start Docker Desktop, or choose -MySqlMode external/service.' }
            $envPath = Get-FullRepoPath $MySqlEnvFile
            $compose = Invoke-DatabaseHelper @('docker-config', '--env-file', $envPath)
            New-Item -ItemType Directory -Path $logDir -Force | Out-Null
            # Keep the existing Compose project and named volume. Never run down -v.
            $networks = & $docker.Source network ls --format '{{.Name}}'
            if ($LASTEXITCODE -ne 0) { throw 'Docker is not ready. Start Docker Desktop and retry.' }
            if ($compose.network -notin @($networks)) {
                Start-LoggedProcess $docker.Source @('network', 'create', $compose.network) $repoRoot 'mysql-network' -Wait | Out-Null
            }
            Start-LoggedProcess $docker.Source @('compose', '--env-file', $envPath, '-p', $MySqlProject,
                '-f', (Join-Path $repoRoot 'deploy/mysql.compose.yml'),
                '-f', (Join-Path $repoRoot 'deploy/mysql.local.compose.yml'),
                'up', '-d', 'mysql') $repoRoot 'mysql-start' -Wait | Out-Null
        }
        'service' {
            if ($databaseConfiguration.host -notin @('127.0.0.1', 'localhost', '::1')) {
                throw 'Windows service startup requires a local MYSQL_HOST.'
            }
            $serviceName = $databaseConfiguration.serviceName
            if (-not $serviceName -or $serviceName -notmatch '^[A-Za-z0-9_.-]+$') {
                throw 'Set DEMO_MYSQL_SERVICE or -MySqlService to the exact installed Windows service name.'
            }
            $databaseService = Get-Service -Name $serviceName -ErrorAction Stop
            if ($databaseService.Status -ne 'Running') {
                Microsoft.PowerShell.Management\Start-Service -InputObject $databaseService -ErrorAction Stop
            }
        }
        'external' { Write-Host 'Using the configured existing MySQL instance.' }
        default { throw 'DEMO_MYSQL_MODE must be external, docker or service.' }
    }
    Write-Host "Waiting for authenticated MySQL access (up to $DatabaseTimeoutSeconds seconds)..."
    Invoke-DatabaseHelper @('wait', '--timeout', $DatabaseTimeoutSeconds.ToString()) | Out-Null
}

function Quote-NativeArgument([string]$value) {
    $escaped = [regex]::Replace($value, '(\\*)"', '$1$1\"')
    $escaped = [regex]::Replace($escaped, '(\\+)$', '$1$1')
    return '"' + $escaped + '"'
}

function Start-LoggedProcess([string]$executable, [string[]]$arguments, [string]$directory,
                             [string]$role, [switch]$Wait) {
    $stamp = Get-Date -Format 'yyyyMMdd-HHmmss-fff'
    $stdout = Join-Path $logDir "demo-$role-$stamp.out.log"
    $stderr = Join-Path $logDir "demo-$role-$stamp.err.log"
    $argumentLine = ($arguments | ForEach-Object { Quote-NativeArgument $_ }) -join ' '
    $options = @{
        FilePath = $executable; ArgumentList = $argumentLine; WorkingDirectory = $directory
        WindowStyle = 'Hidden'; PassThru = $true
        RedirectStandardOutput = $stdout; RedirectStandardError = $stderr
    }
    $process = Start-Process @options
    # Cache the handle before waiting/Refresh: PowerShell 5.1 can otherwise lose ExitCode.
    $null = $process.Handle
    if ($Wait) {
        # Wait for the command itself. Start-Process -Wait also waits for descendants,
        # including build helpers that may stay alive after CMake has finished.
        $process.WaitForExit()
        $process.Refresh()
        if ($process.ExitCode -ne 0) {
            # MSBuild writes compiler failures to stdout; stderr can be empty.
            $details = @("$role failed (exit $($process.ExitCode)).",
                "stdout log: $stdout", "stderr log: $stderr")
            foreach ($log in @($stdout, $stderr)) {
                # Read UTF-8 logs explicitly: Windows PowerShell 5.1 otherwise
                # treats BOM-less output as ANSI and garbles localized diagnostics.
                $tail = @(Get-Content -LiteralPath $log -Encoding UTF8 -Tail 20 -ErrorAction SilentlyContinue)
                if ($tail.Count -gt 0) {
                    $details += "Last lines of ${log}:"
                    $details += $tail
                }
            }
            throw ($details -join [Environment]::NewLine)
        }
        Write-Host "$role completed."
    } else { Write-Host "$role log: $stderr" }
    return $process
}

function Resolve-Engine {
    # Match the default CMake CLI: geometry + core + JSON adapter + main.
    # Do not glob src/*.cpp: the optional graph_snapshot_loader.cpp needs OpenSSL
    # and is deliberately excluded from the default CLI target.
    $cliSourceNames = @(
        'grid.cpp', 'idw.cpp', 'marching_squares.cpp', 'road_enclosure.cpp',
        'ring_builder.cpp', 'simplify.cpp',
        'engine.cpp', 'route.cpp', 'road_graph.cpp', 'graph_snapshot.cpp', 'path_geometry.cpp',
        'origin_snap.cpp', 'input_validation.cpp', 'graph_builder.cpp',
        'shortest_path.cpp', 'facility_analysis.cpp', 'reachability.cpp',
        'display_geometry.cpp', 'coverage_analysis.cpp',
        'json_io.cpp', 'json_parser.cpp', 'main.cpp'
    )
    $cliSources = @($cliSourceNames | ForEach-Object {
        Get-Item -LiteralPath (Join-Path $repoRoot "cpp-engine/src/$_")
    })
    $sources = @(
        $cliSources
        Get-ChildItem -LiteralPath (Join-Path $repoRoot 'cpp-engine/include') -Recurse -File
        Get-Item -LiteralPath (Join-Path $repoRoot 'cpp-engine/CMakeLists.txt')
        # Changes to this launcher's compile rules also require a fresh binary.
        Get-Item -LiteralPath $PSCommandPath
    )
    $latestSource = ($sources | Sort-Object LastWriteTimeUtc -Descending | Select-Object -First 1).LastWriteTimeUtc
    $buildRoot = Join-Path $repoRoot "cpp-engine/build/demo-launcher/$EngineConfiguration"
    $cmakeBuild = Join-Path $buildRoot 'cmake'
    $cmakePath = $null
    $cmakeGeneratorArguments = @()
    $vsMajorVersion = $null
    # Prefer the newest supported stable VS instance and its matching CMake.
    # Select it before considering old binaries, so installing VS 2026 takes effect.
    $vswhere = Join-Path ${env:ProgramFiles(x86)} 'Microsoft Visual Studio/Installer/vswhere.exe'
    if (Test-Path -LiteralPath $vswhere -PathType Leaf) {
        foreach ($vsMajor in @(18, 17)) {
            $versionRange = if ($vsMajor -eq 18) { '[18.0,19.0)' } else { '[17.0,18.0)' }
            $vsInstallations = @(& $vswhere -latest -version $versionRange -products '*' -requires `
                Microsoft.VisualStudio.Component.VC.Tools.x86.x64 `
                Microsoft.VisualStudio.Component.VC.CMake.Project -property installationPath)
            if ($LASTEXITCODE -ne 0 -or $vsInstallations.Count -eq 0) { continue }
            $vsInstallation = $vsInstallations[0].Trim()
            $bundledCmake = Join-Path $vsInstallation 'Common7/IDE/CommonExtensions/Microsoft/CMake/CMake/bin/cmake.exe'
            if (-not (Test-Path -LiteralPath $bundledCmake -PathType Leaf)) { continue }
            $vsMajorVersion = $vsMajor
            $cmakePath = $bundledCmake
            $generator = if ($vsMajor -eq 18) { 'Visual Studio 18 2026' } else { 'Visual Studio 17 2022' }
            $cmakeGeneratorArguments = @('-G', $generator, '-A', 'x64',
                "-DCMAKE_GENERATOR_INSTANCE=$vsInstallation")
            if ($vsMajor -eq 18) { $cmakeBuild = Join-Path $buildRoot 'cmake-vs18' }
            break
        }
    }
    if (-not $cmakePath) {
        $cmake = Get-Command cmake -ErrorAction SilentlyContinue
        if ($cmake) { $cmakePath = $cmake.Source }
    }
    if ($vsMajorVersion -eq 18) {
        # Keep VS 2022 caches and binaries intact; only reuse this toolchain's output.
        $candidatePaths = @(
            (Join-Path $cmakeBuild 'isochrone_engine.exe'),
            (Join-Path $cmakeBuild "$EngineConfiguration/isochrone_engine.exe")
        )
    } else {
        $candidatePaths = @(
            (Join-Path $repoRoot "cpp-engine/build/walkway/$EngineConfiguration/isochrone_engine.exe"),
            (Join-Path $repoRoot "cpp-engine/build/poi-route/$EngineConfiguration/isochrone_engine.exe"),
            (Join-Path $buildRoot 'isochrone_engine.exe'),
            (Join-Path $cmakeBuild 'isochrone_engine.exe'),
            (Join-Path $cmakeBuild "$EngineConfiguration/isochrone_engine.exe"),
            (Join-Path $repoRoot "cpp-engine/build/$EngineConfiguration/isochrone_engine.exe")
        )
    }
    # An explicitly configured engine remains a candidate, subject to the same checks.
    if ($env:CPP_ENGINE_PATH) { $candidatePaths += Get-FullRepoPath $env:CPP_ENGINE_PATH }
    $candidate = $candidatePaths | Where-Object { Test-Path -LiteralPath $_ -PathType Leaf } |
        Where-Object {
            try {
                $engineHealth = & $_ --health | ConvertFrom-Json
                $engineHealth.buildMode -eq $EngineConfiguration -and $engineHealth.walkway -eq $true
            }
            catch { $false }
        } | ForEach-Object { Get-Item -LiteralPath $_ } | Sort-Object LastWriteTimeUtc -Descending |
        Select-Object -First 1
    if (-not $BuildEngine -and $candidate -and $candidate.LastWriteTimeUtc -ge $latestSource) {
        return $candidate.FullName
    }
    if ($Action -eq 'check') { throw 'Engine is missing or out of date. Run start to rebuild it.' }
    New-Item -ItemType Directory -Path $buildRoot -Force | Out-Null
    if ($cmakePath) {
        Write-Host "Building the $EngineConfiguration engine with CMake: $cmakePath (isolated launcher build directory)..."
        $configureArguments = @('-S', (Join-Path $repoRoot 'cpp-engine'), '-B',
            $cmakeBuild, "-DCMAKE_BUILD_TYPE=$EngineConfiguration") + $cmakeGeneratorArguments
        Start-LoggedProcess $cmakePath $configureArguments $repoRoot 'cmake-configure' -Wait | Out-Null
        Start-LoggedProcess $cmakePath @('--build', $cmakeBuild, '--config', $EngineConfiguration,
            '--target', 'isochrone_engine') $repoRoot 'cmake-build' -Wait | Out-Null
        foreach ($path in @((Join-Path $cmakeBuild "$EngineConfiguration/isochrone_engine.exe"),
                            (Join-Path $cmakeBuild 'isochrone_engine.exe'))) {
            if (Test-Path -LiteralPath $path -PathType Leaf) { return $path }
        }
        throw 'CMake completed but the engine executable was not found.'
    }
    $compiler = Get-Command g++ -ErrorAction SilentlyContinue
    if (-not $compiler) { throw 'Install CMake plus a C++ compiler, or put MinGW g++ on PATH.' }
    $version = & $compiler.Source -dumpversion
    $major = [int](($version | Select-Object -First 1).Split('.')[0])
    $standard = if ($major -ge 10) { '-std=c++20' } else { '-std=c++2a' }
    $output = Join-Path $buildRoot 'isochrone_engine.exe'
    $pending = Join-Path $buildRoot 'isochrone_engine.pending.exe'
    $flags = if ($EngineConfiguration -eq 'Debug') { @('-O0', '-g') } else { @('-O2', '-DNDEBUG') }
    $arguments = @($standard) + $flags + @('-Wall', '-Wextra', '-Wpedantic',
        '-I', (Join-Path $repoRoot 'cpp-engine/include'))
    $arguments += @($cliSources | Select-Object -ExpandProperty FullName)
    $arguments += @('-o', $pending)
    Write-Host 'CMake not found; building the default CLI with MinGW g++ (no optional snapshot loader/OpenSSL)...'
    Start-LoggedProcess $compiler.Source $arguments $repoRoot 'gcc-build' -Wait | Out-Null
    Move-Item -LiteralPath $pending -Destination $output -Force
    return $output
}

function Test-EngineContract([string]$engine) {
    $info = New-Object System.Diagnostics.ProcessStartInfo
    $info.FileName = $engine
    $info.WorkingDirectory = $repoRoot
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.RedirectStandardInput = $true
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    $info.StandardOutputEncoding = [System.Text.Encoding]::UTF8
    $info.StandardErrorEncoding = [System.Text.Encoding]::UTF8
    $process = New-Object System.Diagnostics.Process
    $process.StartInfo = $info
    try {
        $process.Start() | Out-Null
        $output = $process.StandardOutput.ReadToEndAsync()
        $errors = $process.StandardError.ReadToEndAsync()
        $fixturePath = Join-Path $repoRoot 'contracts/engine-local-experiment.input.example.json'
        $fixture = Get-Content -LiteralPath $fixturePath -Raw -Encoding UTF8
        $bytes = [System.Text.Encoding]::UTF8.GetBytes($fixture)
        $process.StandardInput.BaseStream.Write($bytes, 0, $bytes.Length)
        $process.StandardInput.Close()
        if (-not $process.WaitForExit(30000)) {
            $process.Kill()
            throw 'Engine contract check timed out.'
        }
        $result = $output.GetAwaiter().GetResult() | ConvertFrom-Json
        if ($process.ExitCode -ne 0 -or $result.success -ne $true -or
            $result.schemaVersion -ne 2 -or
            $result.result.PSObject.Properties.Name -notcontains 'localGrayZones') {
            throw "Engine lacks the current local-experiment contract. Rebuild with -BuildEngine. $($errors.GetAwaiter().GetResult())"
        }
    } finally { $process.Dispose() }
}

function Wait-ForReady([scriptblock]$check, $process, [string]$name) {
    $timer = [System.Diagnostics.Stopwatch]::StartNew()
    while ($timer.Elapsed.TotalSeconds -lt 30) {
        $process.Refresh()
        if ($process.HasExited) {
            $process.WaitForExit()
            throw "$name exited early (code $($process.ExitCode)); see its log."
        }
        if (& $check) { return }
        Start-Sleep -Milliseconds 250
    }
    throw "$name did not become ready within 30 seconds; see its log."
}

function Test-AnalysisRoundTrip($request, [string]$endpoint, [string]$resultEndpoint,
                                 [string]$expectedMode) {
    $accepted = Invoke-ApiJson "$frontendUrl/api/v1/$endpoint" 'Post' $request
    if (-not $accepted.analysisId) { throw "$endpoint did not return analysisId." }
    $timer = [System.Diagnostics.Stopwatch]::StartNew()
    while ($timer.Elapsed.TotalSeconds -lt 35) {
        $state = Invoke-ApiJson "$frontendUrl/api/v1/$resultEndpoint/$($accepted.analysisId)"
        if ($state.status -eq 'failed') { throw "$endpoint failed: $($state.error)" }
        if ($state.status -eq 'completed') {
            if ($expectedMode -and ($state.result.mode -ne $expectedMode -or
                $state.result.thresholdSeconds -ne 180 -or $state.result.notForMainReport -ne $true)) {
                throw 'Local response is not the independent 180-second experiment.'
            }
            return
        }
        Start-Sleep -Milliseconds 250
    }
    throw "$endpoint did not complete within 35 seconds (engine limit: 25 seconds)."
}

$mutexKey = Get-TextHash "$repoRoot|$BackendPort|$FrontendPort"
$mutex = New-Object System.Threading.Mutex($false, "Local\LivingCircleDemo-$mutexKey")
try {
    try { $lockHeld = $mutex.WaitOne(0) } catch [System.Threading.AbandonedMutexException] { $lockHeld = $true }
    if (-not $lockHeld) { throw 'Another launcher command is in progress. Try again shortly.' }
    if ($Action -eq 'stop') { Stop-Service; return }
    if ($Action -eq 'status') {
        $state = Read-ServiceState
        if ($null -eq $state) {
            Write-Host 'No managed service. Ports may be occupied by separately started services.'
        } else {
            foreach ($record in $state.processes) {
                $status = if ($null -ne (Get-MatchingProcess $record)) { 'running' } else { 'exited/PID changed' }
                $label = if ($record.primary) { $record.role } else { "$($record.role) child" }
                Write-Host "${label}: $status (PID $($record.id))"
            }
            Write-Host "Main page: $frontendUrl/"
            if ($state.version -eq 2 -or ($state.version -eq 3 -and $state.editorEnabled)) {
                Write-Host "Network editor: http://127.0.0.1:$($state.editorPort)/"
            } elseif ($state.version -eq 1) {
                Write-Host 'Legacy two-service session. Run restart to add the separate editor page.'
            }
            Write-Host "Engine: $($state.engine)"
            if ($state.graphStorage -eq 'chunks') {
                Write-Host "Graph catalog: $($state.graphCatalog); region version: $($state.packageVersionId)"
            } else { Write-Host "Local network: $($state.localNetwork)" }
            if ($state.version -eq 3) {
                Write-Host "Storage: $($state.storageBackend); MySQL mode: $($state.databaseMode) (launch configuration)."
                Write-Host 'Use db-status to inspect the configured database now.'
            }
        }
        Write-Host "Port $BackendPort listening: $(Test-PortOpen $BackendPort)"
        Write-Host "Port $FrontendPort listening: $(Test-PortOpen $FrontendPort)"
        if (-not $state -or $state.version -ne 3 -or $state.editorEnabled) {
            $reportedEditorPort = if ($state -and $state.version -ge 2) { [int]$state.editorPort } else { $EditorPort }
            Write-Host "Editor port $reportedEditorPort listening: $(Test-PortOpen $reportedEditorPort)"
        }
        return
    }
    if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { throw "Required file missing: $python" }
    if ($MySqlMode) { Set-LaunchEnvironment 'DEMO_MYSQL_MODE' $MySqlMode }
    if ($MySqlService) { Set-LaunchEnvironment 'DEMO_MYSQL_SERVICE' $MySqlService }
    $databaseConfiguration = Invoke-DatabaseHelper @('config')
    if ($Action -like 'db-*') {
        if ($Action -eq 'db-status') {
            Invoke-DatabaseHelper @('status') | Format-List | Out-Host
            return
        }
        if ($Action -eq 'db-import' -and -not $RegionDirectory) {
            throw 'db-import requires -RegionDirectory pointing to the package to import and publish.'
        }
        if ($Action -eq 'db-cache-import') {
            if (-not $CacheJsonDirectory -and -not $LegacySqlitePath) {
                throw 'db-cache-import requires -CacheJsonDirectory and/or -LegacySqlitePath.'
            }
            $cacheState = Read-ServiceState
            if ($cacheState -and @($cacheState.processes | Where-Object { $null -ne (Get-MatchingProcess $_) }).Count -gt 0) {
                throw 'Stop this launcher before importing caches. Also stop any separately started file-cache writers.'
            }
        }
        Start-DemoDatabase
        $operation = switch ($Action) {
            'db-init' { @('init') }
            'db-backfill' { @('backfill') }
            'db-import' { @('import-region', '--directory', (Get-FullRepoPath $RegionDirectory)) }
            'db-cache-import' {
                $options = @('import-cache')
                if ($CacheJsonDirectory) { $options += @('--json-dir', (Get-FullRepoPath $CacheJsonDirectory)) }
                if ($LegacySqlitePath) { $options += @('--legacy-sqlite', (Get-FullRepoPath $LegacySqlitePath)) }
                $options
            }
        }
        if ($operation) { Invoke-DatabaseHelper @($operation) | Format-List | Out-Host }
        else { Write-Host 'MySQL is accepting authenticated connections. No schema or data was changed.' }
        return
    }
    if ($BackendPort -eq $FrontendPort) {
        throw 'Enabled backend, main page and editor ports must be different.'
    }
    if ($databaseConfiguration.storageBackend -eq 'mysql' -and $LocalNetworkPath) {
        throw '-LocalNetworkPath is only available in file mode; MySQL mode uses the selected published region.'
    }
    if ($databaseConfiguration.databaseRequired) {
        if ($Action -ne 'check') { Start-DemoDatabase }
        Invoke-DatabaseHelper @('ready') | Out-Null
    }
    if ($LocalNetworkPath) {
        Set-LaunchEnvironment 'LOCAL_EXPERIMENT_NETWORK_PATH' (Get-FullRepoPath $LocalNetworkPath)
    }
    $configurationText = & $python -B (Join-Path $repoRoot 'backend/scripts/demo_preflight.py') --paths-only
    if ($LASTEXITCODE -ne 0) { throw 'Region configuration failed; see the preceding error.' }
    $regionConfiguration = $configurationText | ConvertFrom-Json
    # A published native package is read-only even when file-mode authoring is
    # enabled globally. Resolve editor startup from the selected region.
    $editorEnabled = [bool]$regionConfiguration.editorEnabled
    if ($editorEnabled -and ($BackendPort -eq $EditorPort -or $FrontendPort -eq $EditorPort)) {
        throw 'Enabled backend, main page and editor ports must be different.'
    }
    $chunkedFileRegion = $regionConfiguration.storageBackend -eq 'file' -and
        $regionConfiguration.graphStorage -eq 'chunks'
    if ($chunkedFileRegion -and $LocalNetworkPath) {
        throw '-LocalNetworkPath requires a v1 single-file region; native v2 uses its published graph catalog.'
    }
    $syntheticPath = $regionConfiguration.syntheticNetworkPath
    $localPath = $regionConfiguration.localNetworkPath
    $requiredPaths = @($python, (Join-Path $frontendDir 'node_modules/vite/bin/vite.js'))
    if ($regionConfiguration.storageBackend -eq 'file' -and -not $chunkedFileRegion) {
        $requiredPaths += @($localPath, $syntheticPath)
    }
    foreach ($path in $requiredPaths) {
        if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { throw "Required file missing: $path" }
    }
    $nodeCommand = Get-Command node -ErrorAction SilentlyContinue
    if (-not $nodeCommand) { throw 'Node.js is not on PATH.' }
    $fingerprint = Get-ConfigurationFingerprint $localPath $syntheticPath $regionConfiguration.regionFiles
    if ($Action -eq 'restart') { Stop-Service }
    $existing = Read-ServiceState
    if ($existing) {
        $live = @($existing.processes | Where-Object { $null -ne (Get-MatchingProcess $_) })
        if ($live.Count -gt 0) {
            $livePrimary = @($live | Where-Object { $_.primary })
            $expectedCount = if ($editorEnabled) { 3 } else { 2 }
            if ($livePrimary.Count -eq $expectedCount -and $existing.version -eq 3 -and
                $existing.editorEnabled -eq $editorEnabled -and
                $existing.editorPort -eq $EditorPort -and -not $BuildEngine -and
                $existing.fingerprint -eq $fingerprint -and
                (Test-ApiReady) -and (Test-FrontendReady) -and (-not $editorEnabled -or (Test-EditorReady))) {
                Write-Host "Main page is already running: $frontendUrl/"
                if ($editorEnabled) { Write-Host "Network editor is already running: $editorUrl/" }
                $keepServices = $true
                return
            }
            if ($BuildEngine -or $existing.fingerprint -ne $fingerprint -or
                $existing.version -ne 3 -or $existing.editorPort -ne $EditorPort -or
                $existing.editorEnabled -ne $editorEnabled) {
                throw 'Source code, network or editor port configuration changed. Run restart to reload it.'
            }
            throw 'A managed service exited or is unhealthy. Check the logs and run restart.'
        }
        Remove-Item -LiteralPath $statePath -Force
    }
    if ($Action -ne 'check') {
        $applicationPorts = @($BackendPort, $FrontendPort)
        if ($editorEnabled) { $applicationPorts += $EditorPort }
        foreach ($port in $applicationPorts) {
            if (Test-PortOpen $port) {
                throw "Port $port is occupied by a service not owned by this launcher. Stop it yourself or select other ports. It was NOT reused or stopped."
            }
        }
    }
    New-Item -ItemType Directory -Path $logDir -Force | Out-Null
    $engine = Resolve-Engine
    Test-EngineContract $engine
    Set-LaunchEnvironment 'CPP_ENGINE_PATH' $engine
    Set-LaunchEnvironment 'REGION_ID' $regionConfiguration.regionId
    if ($regionConfiguration.storageBackend -eq 'file' -and -not $chunkedFileRegion) {
        Set-LaunchEnvironment 'SYNTHETIC_NETWORK_PATH' $syntheticPath
        Set-LaunchEnvironment 'LOCAL_EXPERIMENT_NETWORK_PATH' $localPath
        Set-LaunchEnvironment 'POI_MAP_ASSET_PATH' $regionConfiguration.poiMapAssetPath
    }
    Set-LaunchEnvironment 'DEMO_BACKEND_PORT' $BackendPort.ToString()
    Set-LaunchEnvironment 'DEMO_FRONTEND_PORT' $FrontendPort.ToString()
    Set-LaunchEnvironment 'DEMO_EDITOR_PORT' $EditorPort.ToString()
    Set-LaunchEnvironment 'PYTHONIOENCODING' 'utf-8'
    $preflightText = & $python -B (Join-Path $repoRoot 'backend/scripts/demo_preflight.py')
    if ($LASTEXITCODE -ne 0) { throw 'Python/network preflight failed; see the preceding error.' }
    $preflight = $preflightText | ConvertFrom-Json
    Write-Host "Engine contract verified: $engine"
    if ($chunkedFileRegion) {
        Write-Host "Region catalog verified: $($preflight.regionId); graph chunks are validated when selected."
        Write-Host "Graph catalog: $($preflight.graphCatalogPath); $($preflight.graphChunkCount) chunks, $($preflight.nodeCount) nodes, $($preflight.edgeCount) edges (catalog counts)."
        Write-Host "Published region version: $($preflight.packageVersionId); editor is disabled."
    } else { Write-Host "Region package verified: $($preflight.regionId)" }
    if ($regionConfiguration.storageBackend -eq 'mysql') {
        Write-Host "MySQL region version: $($preflight.packageVersionId); editor is disabled."
    } elseif (-not $chunkedFileRegion) {
        Write-Host "Local network: $localPath ($($preflight.localSource); no unverified real-world claims)"
    }
    if ($Action -eq 'check') {
        if ($chunkedFileRegion) {
            Write-Host 'Dependencies, region catalog and engine contract passed. No graph chunks or sample analyses were checked.'
        } else { Write-Host 'Dependencies, network inputs and engine contract passed.' }
        return
    }
    $state = [pscustomobject]@{
        version = 3; repoRoot = $repoRoot; backendPort = $BackendPort; frontendPort = $FrontendPort
        editorPort = $EditorPort; editorEnabled = $editorEnabled
        storageBackend = $regionConfiguration.storageBackend; databaseMode = $databaseConfiguration.mode
        graphStorage = $regionConfiguration.graphStorage; graphCatalog = $regionConfiguration.graphCatalogPath
        packageVersionId = $regionConfiguration.packageVersionId
        sessionId = [Guid]::NewGuid().ToString(); fingerprint = $fingerprint
        engine = $engine; localNetwork = $localPath; processes = @()
        regionId = $preflight.regionId; regionRevision = $preflight.regionRevision
    }
    $ownedSessionId = $state.sessionId
    $backend = Start-LoggedProcess $python @('-B', '-m', 'uvicorn', 'app.main:app',
        '--app-dir', 'backend', '--host', '127.0.0.1', '--port', $BackendPort.ToString()) $repoRoot 'backend'
    $ownedProcesses += Get-ProcessRecord $backend 'backend' -Primary -Executable $python
    $state.processes = $ownedProcesses
    Save-ServiceState $state
    Wait-ForReady { Test-ApiReady } $backend 'Python API'
    $frontend = Start-LoggedProcess $nodeCommand.Source @((Join-Path $frontendDir 'scripts/demo-vite.mjs')) $frontendDir 'frontend'
    $ownedProcesses += Get-ProcessRecord $frontend 'frontend' -Primary -Executable $nodeCommand.Source
    $state.processes = $ownedProcesses
    Save-ServiceState $state
    Wait-ForReady { Test-FrontendReady } $frontend 'Vite frontend'
    $applicationProcesses = @($backend, $frontend)
    if ($editorEnabled) {
        $editor = Start-LoggedProcess $nodeCommand.Source @((Join-Path $frontendDir 'scripts/demo-vite.mjs'), '--editor') $frontendDir 'editor'
        $ownedProcesses += Get-ProcessRecord $editor 'editor' -Primary -Executable $nodeCommand.Source
        $applicationProcesses += $editor
        $state.processes = $ownedProcesses
        Save-ServiceState $state
        Wait-ForReady { Test-EditorReady } $editor 'Vite network editor'
    }
    # Persist known descendants too, so an exited venv shim does not hide its Python child.
    $snapshot = @(Get-CimInstance Win32_Process -ErrorAction Stop)
    $descendants = @()
    foreach ($record in $ownedProcesses) { $descendants += @(Get-DescendantRecords $record $snapshot) }
    $ownedProcesses += $descendants
    $state.processes = $ownedProcesses
    Save-ServiceState $state
    $proxyHealth = Invoke-ApiJson "$frontendUrl/api/v1/health"
    if ($proxyHealth.status -ne 'ok') { throw 'Frontend proxy did not reach the healthy backend.' }
    $proxyRegion = Invoke-ApiJson "$frontendUrl/api/v1/region"
    if ($proxyRegion.id -ne $preflight.regionId -or $proxyRegion.revision -ne $preflight.regionRevision -or
        $proxyRegion.packageVersionId -ne $preflight.packageVersionId) {
        throw 'Frontend proxy did not load the configured region package.'
    }
    if ($regionConfiguration.storageBackend -eq 'file' -and -not $chunkedFileRegion) {
        Test-AnalysisRoundTrip $preflight.syntheticRequest 'synthetic-analyses' 'analyses' ''
        Test-AnalysisRoundTrip $preflight.localRequest 'local-experiments' 'local-experiments' 'local_experiment'
        Write-Host 'Verified: region package and frontend proxy -> Python -> C++, for both synthetic and local modes.'
    } elseif ($chunkedFileRegion) {
        Write-Host 'Native graph catalog and frontend proxy are ready. No graph chunks or sample analyses were checked.'
    } else { Write-Host 'MySQL release headers and frontend proxy are ready. No sample analysis was submitted.' }
    Write-Host "Main page: $frontendUrl/"
    if ($editorEnabled) { Write-Host "Network editor: $editorUrl/" }
    Write-Host 'These demo data do not establish a verified real-world facility report.'
    $mutex.ReleaseMutex()
    $lockHeld = $false
    if ($Action -eq 'run') {
        Write-Host 'Press Ctrl+C to stop the services started by this invocation.'
        while ($true) {
            Start-Sleep -Seconds 1
            foreach ($service in $applicationProcesses) {
                $service.Refresh()
                if ($service.HasExited) { throw "Service process $($service.Id) exited." }
            }
        }
    }
    $keepServices = $true
    Write-Host 'Services remain in the background. Use start-demo.bat stop to stop them.'
} catch {
    $exitCode = 1
    Write-Host ("ERROR: " + $_.Exception.Message) -ForegroundColor Red
    Write-Host "Logs: $logDir"
} finally {
    if (-not $keepServices -and $ownedProcesses.Count -gt 0) {
        try {
            if (-not $lockHeld) {
                try { $lockHeld = $mutex.WaitOne(5000) }
                catch [System.Threading.AbandonedMutexException] { $lockHeld = $true }
                if (-not $lockHeld) { throw 'Another launcher operation is in progress; retry stop afterward.' }
            }
            Stop-TrackedProcesses $ownedProcesses
            $currentState = Read-ServiceState
            if ($currentState -and $currentState.sessionId -eq $ownedSessionId) {
                Remove-Item -LiteralPath $statePath -Force
            }
        } catch { Write-Warning "Cleanup incomplete: $($_.Exception.Message). Retry the stop command." }
    }
    foreach ($name in $environmentBackup.Keys) {
        [Environment]::SetEnvironmentVariable($name, $environmentBackup[$name], 'Process')
    }
    if ($lockHeld) { $mutex.ReleaseMutex() }
    $mutex.Dispose()
}
exit $exitCode
