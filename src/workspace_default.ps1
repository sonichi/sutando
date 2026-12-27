#!/usr/bin/env pwsh
# Sutando workspace resolver for PowerShell — twin of src/workspace_default.py
# and src/workspace_default.ts. Dot-source this and call Resolve-SutandoWorkspace
# so every Windows .ps1 computes the SAME workspace path as the bash/Python side.
#
#   . "$PSScriptRoot/workspace_default.ps1"
#   $WORKSPACE = Resolve-SutandoWorkspace
#
# Resolution (must match the M0 contract — see CLAUDE.md "Workspace contract"):
#   1. Call src.sutando_config.resolve_workspace() with a working Windows
#      Python (`python`, then `py -3`). This is the same canonical loader used
#      by bash and every runtime, without requiring Git Bash or WSL.
#   2. Fall back to `bash scripts/sutando-config.sh workspace` for installations
#      whose Python is only discoverable inside Git Bash.
#   3. If neither runtime is usable, return <repo>/workspace/ — the same M0
#      baked default the canonical loader would have returned.
#
# NOTE: $SUTANDO_WORKSPACE is intentionally NOT honored. It was dropped as a
# workspace override in v0.8 / #1440; the resolver ignores its value (it only
# fires a one-time deprecation warning when set). The pre-M0 home-directory
# default is gone for the same reason — readers/writers that still target it land
# in a directory no service watches.

function Resolve-SutandoWorkspace {
    # $PSScriptRoot here is src/ (this file's directory), so the repo root is its
    # parent — independent of the caller's CWD.
    $repo = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
    $configScript = Join-Path $repo 'scripts/sutando-config.sh'

    $code = @'
import os
import sys
sys.path.insert(0, os.environ["SUTANDO_RESOLVE_REPO"])
from src.sutando_config import resolve_workspace
print(resolve_workspace(), end="")
'@
    $previousRepo = $env:SUTANDO_RESOLVE_REPO
    $previousPythonEncoding = $env:PYTHONIOENCODING
    $previousPythonUtf8 = $env:PYTHONUTF8
    $previousOutputEncoding = [Console]::OutputEncoding
    $env:SUTANDO_RESOLVE_REPO = $repo
    try {
        # Workspace paths must survive both Python's stdout encoding and PowerShell's decoding.
        $env:PYTHONIOENCODING = 'utf-8'
        $env:PYTHONUTF8 = '1'
        try { [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false) } catch {}
        $candidates = @()
        $python = Get-Command python -ErrorAction SilentlyContinue
        if ($python) { $candidates += ,@($python.Source) }
        $py = Get-Command py -ErrorAction SilentlyContinue
        if ($py) { $candidates += ,@($py.Source, '-3') }

        foreach ($candidate in $candidates) {
            try {
                $exe = $candidate[0]
                $prefixArgs = @($candidate | Select-Object -Skip 1)
                $ws = (& $exe @prefixArgs -c $code 2>$null)
                if ($LASTEXITCODE -eq 0 -and $ws) {
                    return $ws.Trim()
                }
            } catch {
                # Try the next interpreter.
            }
        }

        if (Get-Command bash -ErrorAction SilentlyContinue) {
            try {
                $ws = (& bash $configScript workspace 2>$null)
                if ($LASTEXITCODE -eq 0 -and $ws) {
                    return $ws.Trim()
                }
            } catch {
                # fall through to the in-repo default
            }
        }

        return (Join-Path $repo 'workspace')
    } finally {
        $env:SUTANDO_RESOLVE_REPO = $previousRepo
        $env:PYTHONIOENCODING = $previousPythonEncoding
        $env:PYTHONUTF8 = $previousPythonUtf8
        try { [Console]::OutputEncoding = $previousOutputEncoding } catch {}
    }
}

# Parse a .env into the current process environment (mirrors `set -a; source .env`).
function Import-SutandoDotEnv([string]$envFile) {
    Get-Content $envFile | ForEach-Object {
        $line = $_.Trim()
        if ($line -and -not $line.StartsWith('#')) {
            $kv = $line -split '=', 2
            if ($kv.Length -eq 2) {
                $key = $kv[0].Trim()
                $val = $kv[1].Trim().Trim('"').Trim("'")
                [Environment]::SetEnvironmentVariable($key, $val, 'Process')
            }
        }
    }
}

# The route startup.ps1 will get: asked from the repo folder with .env applied, as it does.
# The caller's folder and environment are put back afterwards. An error names the step, never a value.
function Resolve-SutandoStartupRoute {
    $ErrorActionPreference = 'Stop'
    $step = 'go to the repo folder'
    try {
        $repo = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
        $envFile = Join-Path $repo '.env'
        $before = [Environment]::GetEnvironmentVariables('Process')
        Push-Location $repo
        try {
            $step = 'read .env'
            if (Test-Path $envFile) { Import-SutandoDotEnv $envFile }
            $step = 'read the launch route'
            $route = Resolve-SutandoLaunchRoute
            $step = "put the caller's folder and environment back"
        } finally {
            try {
                foreach ($name in @([Environment]::GetEnvironmentVariables('Process').Keys)) {
                    if (-not $before.ContainsKey($name)) { Remove-Item -LiteralPath "env:$name" }
                }
                foreach ($name in $before.Keys) {
                    if ([Environment]::GetEnvironmentVariable($name) -cne $before[$name]) {
                        [Environment]::SetEnvironmentVariable($name, $before[$name], 'Process')
                    }
                }
            } finally {
                Pop-Location
            }
        }
        return $route
    } catch {
        throw "could not $step"
    }
}

function Resolve-SutandoLaunchRoute {
    # 'powershell' or 'posix': the same answer as `sutando-config.sh launch-route`.
    # With no usable Python or bash the route is 'powershell', the Windows default.
    # Why a setting was not used goes to stderr, from the reader that answered; one that failed stays quiet.
    $ErrorActionPreference = 'Continue'     # a reader's stderr line is a message here, not a failure
    $repo = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
    $code = @'
import os
import sys
sys.path.insert(0, os.environ["SUTANDO_RESOLVE_REPO"])
from src.sutando_config import resolve_launch_route
print(resolve_launch_route(), end="")
'@
    $previousRepo = $env:SUTANDO_RESOLVE_REPO
    $env:SUTANDO_RESOLVE_REPO = $repo
    try {
        $candidates = @()
        $python = Get-Command python -ErrorAction SilentlyContinue
        if ($python) { $candidates += ,@($python.Source) }
        $py = Get-Command py -ErrorAction SilentlyContinue
        if ($py) { $candidates += ,@($py.Source, '-3') }
        foreach ($candidate in $candidates) {
            try {
                $prefixArgs = @($candidate | Select-Object -Skip 1)
                $said = @(& $candidate[0] @prefixArgs -c $code 2>&1)
                $route = $said | Where-Object { $_ -isnot [System.Management.Automation.ErrorRecord] }
                if ($LASTEXITCODE -eq 0 -and $route) {
                    $said | Where-Object { $_ -is [System.Management.Automation.ErrorRecord] } |
                        ForEach-Object { [Console]::Error.WriteLine($_.Exception.Message) }
                    return "$route".Trim()
                }
            } catch {
                # Try the next interpreter.
            }
        }
        if (Get-Command bash -ErrorAction SilentlyContinue) {
            try {
                $said = @(& bash (Join-Path $repo 'scripts/sutando-config.sh') launch-route 2>&1)
                $route = $said | Where-Object { $_ -isnot [System.Management.Automation.ErrorRecord] }
                if ($LASTEXITCODE -eq 0 -and $route) {
                    $said | Where-Object { $_ -is [System.Management.Automation.ErrorRecord] } |
                        ForEach-Object { [Console]::Error.WriteLine($_.Exception.Message) }
                    return "$route".Trim()
                }
            } catch {
                # fall through to the default
            }
        }
        return 'powershell'
    } finally {
        $env:SUTANDO_RESOLVE_REPO = $previousRepo
    }
}
