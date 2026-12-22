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
        @{ Body = '{"launch": {"windows_route": "bash"}}'; Route = 'powershell' }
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
    }
    Write-Host "Windows launch route: 3 readers agreed on $($cases.Count) configs and the startup guard held."
} finally {
    $env:SUTANDO_TEST_MODE = $saved.Mode
    $env:SUTANDO_WORKSPACE = $saved.Workspace
    Remove-Item -LiteralPath $temp -Recurse -Force -ErrorAction SilentlyContinue
}
