#!/usr/bin/env pwsh
# The PowerShell, bash and Python launch-route readers agree, and startup.ps1 stops when the
# host selected the posix route. No service is started: only the guard statement runs.
$ErrorActionPreference = 'Stop'
$repo = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$temp = Join-Path ([IO.Path]::GetTempPath()) ('sutando launch route ' + [guid]::NewGuid())
$saved = @{ Mode = $env:SUTANDO_TEST_MODE; Workspace = $env:SUTANDO_WORKSPACE }
New-Item -ItemType Directory -Force -Path $temp | Out-Null

try {
    . (Join-Path $repo 'src/workspace_default.ps1')
    $env:SUTANDO_TEST_MODE = '1'
    $env:SUTANDO_WORKSPACE = $temp
    $config = Join-Path $temp 'sutando.config.local.json'
    # A bare `bash` can be the WSL launcher; the readers must be compared under Git for Windows.
    $git = (Get-Command git -ErrorAction Stop).Source
    $gitRoot = Split-Path (Split-Path $git -Parent) -Parent
    $gitBash = @($gitRoot, (Split-Path $gitRoot -Parent)) | ForEach-Object { Join-Path $_ 'bin\bash.exe' } |
        Where-Object { Test-Path $_ } | Select-Object -First 1
    if (-not $gitBash) { throw "Git Bash not found near $git" }

    $tokens = $null
    $errors = $null
    $tree = [System.Management.Automation.Language.Parser]::ParseFile(
        (Join-Path $repo 'src/startup.ps1'), [ref]$tokens, [ref]$errors)
    if ($errors.Count) { throw 'Startup has PowerShell parse errors.' }
    $guards = @($tree.FindAll({ param($node)
        $node -is [System.Management.Automation.Language.IfStatementAst] -and
        $node.Clauses[0].Item1.Extent.Text -match 'Resolve-SutandoLaunchRoute'
    }, $false))
    if ($guards.Count -ne 1) { throw "Expected one launch-route guard in startup.ps1, found $($guards.Count)." }
    $guardScript = Join-Path $temp 'guard.ps1'
    Set-Content -LiteralPath $guardScript -Encoding utf8 -Value @(
        ". '$((Join-Path $repo 'src/workspace_default.ps1') -replace "'", "''")'",
        $guards[0].Extent.Text,
        "Write-Host 'started'")

    $cases = @(
        @{ Body = '{}'; Route = 'powershell' },
        @{ Body = '{"launch": {"windows_route": "powershell"}}'; Route = 'powershell' },
        @{ Body = '{"launch": {"windows_route": "posix"}}'; Route = 'posix' },
        @{ Body = '{"launch": {"windows_route": "bash"}}'; Route = 'powershell'; Why = "got 'bash'; using powershell" },
        @{ Body = '{"launch": '; Route = 'powershell'; Why = 'cannot read launch\.windows_route' }
    )
    foreach ($case in $cases) {
        Set-Content -LiteralPath $config -Encoding utf8 -Value $case.Body
        $fromPwsh = Resolve-SutandoLaunchRoute
        $fromPython = (& python -c "import sys; sys.path.insert(0, r'$repo'); from src.sutando_config import resolve_launch_route; print(resolve_launch_route(), end='')" 2>$null)
        if ($LASTEXITCODE -ne 0) { throw "Python reader failed for $($case.Body)" }
        $fromBash = (& $gitBash (Join-Path $repo 'scripts/sutando-config.sh') launch-route 2>$null)
        if ($LASTEXITCODE -ne 0) { throw "bash reader failed for $($case.Body)" }
        foreach ($got in @{ pwsh = $fromPwsh; python = $fromPython; bash = $fromBash }.GetEnumerator()) {
            if ("$($got.Value)".Trim() -ne $case.Route) {
                throw "$($got.Key) reader gave '$($got.Value)' for $($case.Body); expected $($case.Route)"
            }
        }

        $out = (& pwsh -NoProfile -File $guardScript 2>&1 | Out-String)
        $code = $LASTEXITCODE
        if ($case.Route -eq 'powershell') {
            if ($code -ne 0 -or $out -notmatch 'started') { throw "Guard stopped the powershell route: exit $code, $out" }
        } else {
            if ($code -ne 1 -or $out -match 'started') { throw "Guard let the posix route through: exit $code, $out" }
            if ($out -notmatch 'bash src/startup\.sh') { throw "Guard did not name the other launcher: $out" }
        }
        # A setting that was not used is explained in one line; a good one says nothing.
        $lines = @($out -split '\r?\n' | Where-Object { $_ -match 'sutando config:' })
        if ($case.Why) {
            if ($lines.Count -ne 1 -or $lines[0] -notmatch $case.Why) { throw "Expected one line saying why for $($case.Body), got: $out" }
        } elseif ($lines.Count) {
            throw "A good config was explained: $out"
        }
        $answer = @(& pwsh -NoProfile -Command ". '$((Join-Path $repo 'src/workspace_default.ps1') -replace "'", "''")'; Resolve-SutandoLaunchRoute" 2>$null)
        if ($answer.Count -ne 1 -or $answer[0] -ne $case.Route) { throw "The function returned more than the route: $answer" }
    }

    # A Python that cannot answer (the Store stub, for one) is passed over without a word.
    $stubDir = Join-Path $temp 'stub'
    New-Item -ItemType Directory -Force -Path $stubDir | Out-Null
    Set-Content -LiteralPath (Join-Path $stubDir 'python.cmd') -Encoding ascii -Value '@echo stub was asked 1>&2', '@exit /b 9009'
    Set-Content -LiteralPath $config -Encoding utf8 -Value '{}'
    $savedPath = $env:PATH
    try {
        $env:PATH = "$stubDir;$env:PATH"
        $out = (& pwsh -NoProfile -File $guardScript 2>&1 | Out-String)
        $code = $LASTEXITCODE
    } finally {
        $env:PATH = $savedPath
    }
    if ($code -ne 0 -or $out -notmatch 'started' -or $out -match 'stub was asked') { throw "A failed Python was not passed over quietly: exit $code, $out" }

    # The same readers from a checkout whose path holds an apostrophe, asked from a folder outside it.
    $copy = Join-Path $temp "it's here"
    foreach ($rel in 'scripts/sutando-config.sh', 'scripts/python-binary.sh', 'src/sutando_config.py',
                     'src/workspace_default.ps1', 'sutando.config.json') {
        New-Item -ItemType Directory -Force -Path (Split-Path (Join-Path $copy $rel) -Parent) | Out-Null
        Copy-Item -LiteralPath (Join-Path $repo $rel) -Destination (Join-Path $copy $rel)
    }
    $askPwsh = ". '$((Join-Path $copy 'src/workspace_default.ps1') -replace "'", "''")'; Resolve-SutandoLaunchRoute"
    Push-Location $temp
    try {
        foreach ($case in $cases[0], $cases[2]) {
            Set-Content -LiteralPath $config -Encoding utf8 -Value $case.Body
            $fromPwsh = (& pwsh -NoProfile -Command $askPwsh)
            $fromBash = (& $gitBash (Join-Path $copy 'scripts/sutando-config.sh') launch-route 2>$null)
            if ($LASTEXITCODE -ne 0) { throw "bash reader failed in a checkout with an apostrophe for $($case.Body)" }
            if ("$fromPwsh".Trim() -ne $case.Route -or "$fromBash".Trim() -ne $case.Route) {
                throw "In a checkout with an apostrophe pwsh gave '$fromPwsh' and bash '$fromBash' for $($case.Body); expected $($case.Route)"
            }
        }
    } finally {
        Pop-Location
    }
    Write-Host "Windows launch route: 3 readers agreed on $($cases.Count) configs, pwsh and bash also from a checkout path with an apostrophe, and the startup guard held."
} finally {
    $env:SUTANDO_TEST_MODE = $saved.Mode
    $env:SUTANDO_WORKSPACE = $saved.Workspace
    Remove-Item -LiteralPath $temp -Recurse -Force -ErrorAction SilentlyContinue
}
