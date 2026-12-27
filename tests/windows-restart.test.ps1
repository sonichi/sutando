#!/usr/bin/env pwsh
# Drives src/restart.ps1 against synthetic process tables; no real process is stopped.
$ErrorActionPreference = 'Stop'
$repo = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$restart = Join-Path $repo 'src/restart.ps1'
$temp = Join-Path ([IO.Path]::GetTempPath()) ('sutando restart ' + [guid]::NewGuid())
New-Item -ItemType Directory -Path $temp | Out-Null
$previousWorkspace = $env:SUTANDO_WORKSPACE
$previousTestMode = $env:SUTANDO_TEST_MODE
$previousDefault = $env:SUTANDO_DEFAULT_WORKSPACE
$env:SUTANDO_WORKSPACE = $temp
$env:SUTANDO_TEST_MODE = '1'

# Mocks run inside restart.ps1's script scope, so shared state lives in one reference object.
$RestartTest = @{
    Table = @()
    Kills = [Collections.Generic.List[string]]::new()
    Launches = [Collections.Generic.List[object]]::new()
    Startups = 0
}
function Get-CimInstance { [CmdletBinding()] param([Parameter(Position = 0)]$ClassName) $RestartTest.Table }
function taskkill { $RestartTest.Kills.Add(($args -join ' ')) }
function Wait-Process { [CmdletBinding()] param($Id, $Timeout) }
function Start-Sleep { param($Seconds) }
function pwsh { $RestartTest.Startups++ }
function Start-Process {
    param($FilePath, $ArgumentList, $WindowStyle, $RedirectStandardOutput, $RedirectStandardError)
    $RestartTest.Launches.Add([pscustomobject]@{ ArgumentList = $ArgumentList; Log = $RedirectStandardOutput })
}

function Row([int]$id, [int]$parent, [string]$commandLine) {
    [pscustomobject]@{ ProcessId = $id; ParentProcessId = $parent; CommandLine = $commandLine }
}

function Assert-Kills($name, $table, $restartArgs, $expected) {
    $RestartTest.Table = $table
    $RestartTest.Kills.Clear()
    $RestartTest.Startups = 0
    & $restart @restartArgs | Out-Null
    $actual = @($RestartTest.Kills | Sort-Object)
    $wanted = @($expected | Sort-Object)
    if (($actual -join '|') -cne ($wanted -join '|')) {
        throw "${name}: expected kills [$($wanted -join '; ')] but got [$($actual -join '; ')]"
    }
}

try {
    $self = $PID
    $services = @(
        (Row 20 1 'node tsx C:\sutando\src\web-client.ts'),
        (Row 40 1 'claude --resume unrelated-session'),
        (Row 41 1 $null)
    )

    # Chat restart: task-dispatcher -> claude --print -> bash -> restart.ps1.
    $table = $services + @(
        (Row 10 1 'pwsh -NoProfile -File C:\sutando\src\task-dispatcher.ps1'),
        (Row 11 10 'claude --print --output-format json --resume abc'),
        (Row 12 11 'bash -c "pwsh -File src/restart.ps1"'),
        (Row $self 12 'pwsh -File C:\sutando\src\restart.ps1 -Detached'),
        (Row 30 5 'claude --name sutando-core --dangerously-skip-permissions')
    )
    Assert-Kills 'dispatcher ancestor' $table @{ Detached = $true } @(
        '/PID 10 /F', '/PID 20 /T /F', '/PID 30 /T /F')
    if ($RestartTest.Startups -ne 1) { throw 'detached restart did not run startup exactly once' }

    # Core restart: sutando-core -> restart.ps1 (StopOnly never relaunches).
    $table = $services + @(
        (Row 10 1 'pwsh -NoProfile -File C:\sutando\src\task-dispatcher.ps1'),
        (Row 30 5 'claude --name sutando-core --dangerously-skip-permissions'),
        (Row 31 30 'pwsh -File C:\sutando\src\stop.ps1'),
        (Row $self 31 'pwsh -File C:\sutando\src\restart.ps1 -StopOnly')
    )
    Assert-Kills 'core ancestor' $table @{ StopOnly = $true } @('/PID 10 /T /F', '/PID 20 /T /F', '/PID 30 /F')
    if ($RestartTest.Startups -ne 0 -or $RestartTest.Launches.Count -ne 0) { throw 'StopOnly started or relaunched' }

    # A detached instance whose launcher exited owns no service ancestor.
    $table = $services + @(
        (Row 10 1 'pwsh -NoProfile -File C:\sutando\src\task-dispatcher.ps1'),
        (Row $self 99999 'pwsh -File restart.ps1 -Detached')
    )
    Assert-Kills 'orphan' $table @{ Detached = $true } @('/PID 10 /T /F', '/PID 20 /T /F')

    # Recycled parent ids can form a cycle; the ancestor walk must still terminate.
    $cycle = $services + @(
        (Row 60 $self 'pwsh -File C:\sutando\src\watch-tasks-stream.ps1'),
        (Row $self 60 'pwsh -File restart.ps1 -Detached')
    )
    Assert-Kills 'cycle' $cycle @{ Detached = $true } @('/PID 20 /T /F', '/PID 60 /F')

    # A plain restart only relaunches itself detached; the stop happens in that instance.
    Assert-Kills 'launcher' $table @{} @()
    if ($RestartTest.Launches.Count -ne 1 -or $RestartTest.Startups -ne 0) { throw 'restart did not relaunch detached exactly once' }
    . (Join-Path $repo 'scripts/native-arguments.ps1')
    $expectedArgs = ConvertTo-NativeArgumentString @('-NoProfile', '-File', $restart, '-Detached', '-LauncherPid', $PID)
    if ($RestartTest.Launches[0].ArgumentList -cne $expectedArgs -or
        -not $RestartTest.Launches[0].Log.EndsWith((Join-Path 'logs' 'restart.log'))) {
        throw "detached relaunch changed: $($RestartTest.Launches[0] | ConvertTo-Json -Compress)"
    }

    # A route startup.ps1 would refuse stops nothing, launched or detached; -StopOnly never asks.
    Set-Content -LiteralPath (Join-Path $temp 'sutando.config.local.json') -Encoding utf8 -Value '{"launch": {"windows_route": "posix"}}'
    $RestartTest.Launches.Clear()
    foreach ($restartArgs in @{}, @{ Detached = $true }) {
        $global:LASTEXITCODE = 0
        Assert-Kills "refused route $($restartArgs.Keys)" $table $restartArgs @()
        if ($LASTEXITCODE -ne 1) { throw "a refused route exited $LASTEXITCODE" }
        if ($RestartTest.Launches.Count -or $RestartTest.Startups) { throw 'a refused route relaunched or started' }
    }
    Assert-Kills 'StopOnly on the posix route' $table @{ StopOnly = $true } @('/PID 10 /T /F', '/PID 20 /T /F')

    # startup.ps1 asks from the repo folder with .env applied; restart.ps1 has to get the same answer from anywhere.
    $env:SUTANDO_WORKSPACE = $null
    $env:SUTANDO_TEST_MODE = $null
    $checkout = Join-Path $temp 'checkout'
    foreach ($file in 'src/restart.ps1', 'src/startup.ps1', 'src/workspace_default.ps1', 'src/sutando_config.py',
        'scripts/native-arguments.ps1', 'scripts/sutando-config.sh', 'scripts/python-binary.sh') {
        New-Item -ItemType Directory -Force -Path (Split-Path (Join-Path $checkout $file)) | Out-Null
        Copy-Item (Join-Path $repo $file) (Join-Path $checkout $file)
    }
    Set-Content (Join-Path $checkout 'sutando.config.json') '{}'
    $restart = Join-Path $checkout 'src/restart.ps1'
    # startup.ps1 up to the end of its route check: nothing after it is in the copy that runs.
    $startupText = Get-Content (Join-Path $checkout 'src/startup.ps1') -Raw
    $check = [regex]::Match($startupText, "(?s)^.*?\(Resolve-SutandoLaunchRoute\) -ne 'powershell'\) \{.*?\r?\n\}")
    if (-not $check.Success) { throw 'startup.ps1 has no route check' }
    $startupCheck = Join-Path $checkout 'src/startup-check.ps1'
    Set-Content $startupCheck ($check.Value + "`nWrite-Host 'started'") -Encoding utf8

    $elsewhere = Join-Path $temp 'elsewhere'
    $posix = '{"launch": {"windows_route": "posix"}}'
    $relative = '{"workspace": {"path": "ws"}}'
    $named = Join-Path $temp 'named'
    $around = { (Get-Location).Path; Get-ChildItem env: | Sort-Object Name | ForEach-Object { "$($_.Name)=$($_.Value)" } }
    foreach ($case in @(
        @{ Name = 'relative path, posix'; Config = $relative; Repo = $posix; Caller = '{}'; Refused = $true },
        @{ Name = 'relative path, powershell'; Config = $relative; Repo = '{}'; Caller = $posix; Refused = $false },
        @{ Name = 'only in .env, posix'; Config = '{}'; Named = $posix; Refused = $true },
        @{ Name = '.env over the caller, powershell'; Config = '{}'; Named = '{}'; Caller = $posix; Refused = $false
           Preset = (Join-Path $elsewhere 'ws') }
    )) {
        Set-Content (Join-Path $checkout 'sutando.config.local.json') $case.Config
        foreach ($place in @{ Repo = (Join-Path $checkout 'ws'); Caller = (Join-Path $elsewhere 'ws'); Named = $named }.GetEnumerator()) {
            New-Item -ItemType Directory -Force -Path $place.Value | Out-Null
            Set-Content (Join-Path $place.Value 'sutando.config.local.json') ($case[$place.Key] ?? '{}')
        }
        $dotEnv = @('GEMINI_API_KEY=dummy')
        if ($case.ContainsKey('Named')) { $dotEnv += "SUTANDO_DEFAULT_WORKSPACE=`"$named`"" }
        Set-Content (Join-Path $checkout '.env') $dotEnv
        $env:SUTANDO_DEFAULT_WORKSPACE = $case.Preset
        Push-Location $elsewhere
        try {
            $said = & (Get-Process -Id $PID).Path -NoProfile -File $startupCheck 2>&1 | Out-String
            if (($LASTEXITCODE -eq 1) -ne $case.Refused -or ($said -match 'started') -eq $case.Refused) {
                throw "$($case.Name): startup.ps1 exited $LASTEXITCODE and said $said"
            }
            $before = (& $around) -join "`n"
            $global:LASTEXITCODE = 0
            $stops = if ($case.Refused) { @() } else { @('/PID 10 /T /F', '/PID 20 /T /F') }
            Assert-Kills $case.Name $table @{ Detached = $true } $stops
            if (($LASTEXITCODE -eq 1) -ne $case.Refused -or ($RestartTest.Startups -eq 0) -ne $case.Refused) {
                throw "$($case.Name): restart.ps1 and startup.ps1 disagree"
            }
            if (((& $around) -join "`n") -cne $before) { throw "$($case.Name): the caller's folder or environment changed" }
        } finally {
            Pop-Location
        }
    }

    # An error halfway through the check ends startup.ps1, so it stops nothing here either.
    function Assert-Refused($name, $step) {
        $before = (& $around) -join "`n"
        $RestartTest.Launches.Clear()
        foreach ($restartArgs in @{}, @{ Detached = $true }) {
            $global:LASTEXITCODE = 0
            Assert-Kills $name $table $restartArgs @()
            if ($LASTEXITCODE -ne 1 -or $RestartTest.Launches.Count -or $RestartTest.Startups) {
                throw "${name}: exited $LASTEXITCODE, relaunched or started"
            }
        }
        $said = & $restart 6>&1 2>&1 | Out-String
        if ($said -notmatch "nothing was stopped.*$step" -or $said -match 'secret') { throw "${name}: said $said" }
        if (((& $around) -join "`n") -cne $before) { throw "${name}: the caller's folder or environment changed" }
    }
    # Both scripts in their own process: in this file's try block, PowerShell ends a script at errors it otherwise passes.
    function Assert-EnvErrorEndsBoth($name) {
        $said = & (Get-Process -Id $PID).Path -NoProfile -File $startupCheck 2>&1 | Out-String
        if ($LASTEXITCODE -ne 1 -or $said -match 'started') { throw "${name}: startup.ps1 went on and said $said" }
        foreach ($flags in @(), @('-Detached')) {
            $said = & (Get-Process -Id $PID).Path -NoProfile -File $run @flags 2>&1 | Out-String
            if ($LASTEXITCODE -ne 1 -or $said -match 'called|secret' -or $said -notmatch 'nothing was stopped.*could not read \.env') {
                throw "${name}: restart.ps1 $flags said $said"
            }
        }
    }
    $env:SUTANDO_DEFAULT_WORKSPACE = $null
    Push-Location $elsewhere
    try {
        $standIns = 'Get-CimInstance', 'taskkill', 'Wait-Process', 'Start-Sleep', 'pwsh', 'Start-Process'
        $run = Join-Path $checkout 'src/run-restart.ps1'
        Set-Content $run -Encoding utf8 -Value (@($standIns | ForEach-Object { "function $_ { Write-Host 'called $_' }" }) + @(
            "& `"`$PSScriptRoot/restart.ps1`" @args", 'exit $LASTEXITCODE'))
        $dotEnv = Join-Path $checkout '.env'
        Set-Content $dotEnv 'GEMINI_API_KEY=secret'
        $lock = [IO.File]::Open($dotEnv, 'Open', 'ReadWrite', 'None')
        try { Assert-EnvErrorEndsBoth 'a .env another program has locked' } finally { $lock.Close() }
        Set-Content $dotEnv @('GEMINI_API_KEY=secret', 'SUTANDO_HALF_READ=secret', '=secret')
        Assert-EnvErrorEndsBoth 'a .env that fails halfway'
        Assert-Refused 'a .env that fails halfway' 'could not read \.env'

        Set-Content $dotEnv 'GEMINI_API_KEY=secret'
        # The folder is put back for the test's own sake; restart.ps1 is told that it failed.
        & {
            function Pop-Location { Microsoft.PowerShell.Management\Pop-Location; throw 'secret' }
            Assert-Refused 'a folder that cannot be put back' "could not put the caller's folder and environment back"
        }
        Set-Content (Join-Path $checkout 'src/workspace_default.ps1') 'function {'
        Assert-Refused 'a reader that cannot be loaded' 'could not load src/workspace_default\.ps1'
    } finally {
        Pop-Location
    }
    Write-Output 'Windows restart: 5 stop plans, the detached relaunch, the refused route, 4 shared answers and 4 failed checks passed.'
} finally {
    $env:SUTANDO_WORKSPACE = $previousWorkspace
    $env:SUTANDO_TEST_MODE = $previousTestMode
    $env:SUTANDO_DEFAULT_WORKSPACE = $previousDefault
    Remove-Item -Recurse -Force $temp
}
