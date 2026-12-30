#!/usr/bin/env pwsh
$ErrorActionPreference = 'Stop'
$repo = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
. (Join-Path $repo 'scripts/native-arguments.ps1')
$installer = Join-Path $repo 'src/install-cron-runner-task.ps1'
$tree = [Management.Automation.Language.Parser]::ParseFile($installer, [ref]$null, [ref]$null)
$definition = $tree.Find({ param($node)
    $node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq 'Install-SutandoCronTask'
}, $false)
. ([scriptblock]::Create($definition.Extent.Text))

$calls = [Collections.Generic.List[string]]::new()
$existing = $null
function Get-ScheduledTask { param($TaskName, $ErrorAction) return $existing }
function New-ScheduledTaskAction {
    param($Execute, $Argument, $WorkingDirectory)
    $script:action = @{ Execute = $Execute; Arguments = $Argument; WorkingDirectory = $WorkingDirectory }
    return $action
}
function New-ScheduledTaskTrigger {
    param([switch]$Once, $At, $RepetitionInterval, [switch]$AtLogOn, $User)
    $script:triggers += ,@{ Once = [bool]$Once; Interval = $RepetitionInterval; AtLogOn = [bool]$AtLogOn }
    return @{ Enabled = $true }
}
function New-ScheduledTaskSettingsSet {
    param([switch]$AllowStartIfOnBatteries, [switch]$DontStopIfGoingOnBatteries,
        [switch]$StartWhenAvailable, $MultipleInstances, $ExecutionTimeLimit)
    if (-not $StartWhenAvailable -or $MultipleInstances -ne 'IgnoreNew' -or
        -not $AllowStartIfOnBatteries -or -not $DontStopIfGoingOnBatteries) { throw 'Unsafe task settings' }
    return @{}
}
function New-ScheduledTaskPrincipal { param($UserId, $LogonType) return @{ LogonType = $LogonType } }
function Register-ScheduledTask {
    param($TaskName, $Action, $Trigger, $Settings, $Principal, $Description, [switch]$Force)
    $calls.Add('register')
}
function Start-ScheduledTask { param($TaskName) $calls.Add('start') }
function Unregister-ScheduledTask { [CmdletBinding(SupportsShouldProcess)] param($TaskName) $calls.Add('unregister') }
function Invoke-CronReconciliation($Python, $Reconciler) {
    & $Reconciler
    if ($LASTEXITCODE -ne 0) { throw 'Reconciliation failed' }
}
$temp = Join-Path ([IO.Path]::GetTempPath()) ('cron installer 空间 ' + [guid]::NewGuid())
New-Item -ItemType Directory -Path $temp | Out-Null
try {
    $reconciler = Join-Path $temp 'reconcile fixture.ps1'
    Set-Content $reconciler '$calls.Add("reconcile"); $global:LASTEXITCODE = 0' -Encoding utf8
    $runner = Join-Path $temp 'cron runner.ps1'
    $python = Join-Path $temp 'python fixture.exe'
    $triggers = @()
    Install-SutandoCronTask -Name 'fixture' -Runner $runner -Repo $temp -Python $python -Reconciler $reconciler
    if (($calls -join ',') -ne 'register,reconcile,start') { throw "Wrong activation order: $calls" }
    if ($action.Arguments -notlike '*"-Python"*' -or -not $action.Arguments.Contains('"' + $python + '"') -or
        $action.WorkingDirectory -ne $temp) { throw 'Lost executable/path arguments' }
    if ($triggers.Count -ne 2 -or $triggers[0].Interval.TotalMinutes -ne 1 -or -not $triggers[1].AtLogOn) {
        throw 'Missing indefinite minute/logon triggers'
    }
    $existing = [pscustomobject]@{ Actions = @([pscustomobject]@{ Arguments = $action.Arguments }) }
    Install-SutandoCronTask -Name 'fixture' -Runner $runner -Repo $temp -Python $python -Reconciler $reconciler
    $existing = [pscustomobject]@{ Actions = @([pscustomobject]@{ Arguments = 'another installation' }) }
    $failed = $false
    try { Install-SutandoCronTask -Name 'fixture' -Runner $runner -Repo $temp -Python $python } catch { $failed = $true }
    if (-not $failed -or $calls.Count -ne 6) { throw 'Foreign task was replaced' }
    $existing = $null
    $calls.Clear()
    Set-Content $reconciler '$global:LASTEXITCODE = 9' -Encoding utf8
    $failed = $false
    try { Install-SutandoCronTask -Name 'fixture' -Runner $runner -Repo $temp -Python $python -Reconciler $reconciler } catch { $failed = $true }
    if (-not $failed -or ($calls -join ',') -ne 'register,unregister') { throw "A new task survived a reconciliation failure: $calls" }
    $existing = [pscustomobject]@{ Actions = @([pscustomobject]@{ Arguments = $action.Arguments }) }
    $calls.Clear()
    $failed = $false
    try { Install-SutandoCronTask -Name 'fixture' -Runner $runner -Repo $temp -Python $python -Reconciler $reconciler } catch { $failed = $true }
    if (-not $failed -or ($calls -join ',') -ne 'register') { throw "Schedules moved earlier lost their task: $calls" }
    $startupTree = [Management.Automation.Language.Parser]::ParseFile(
        (Join-Path $repo 'src/startup.ps1'), [ref]$null, [ref]$null)
    $startupDefinition = $startupTree.Find({ param($node)
        $node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq 'Install-WindowsSchedules'
    }, $false)
    if (-not $startupDefinition) { throw 'Startup does not install Windows schedules' }
    . ([scriptblock]::Create($startupDefinition.Extent.Text))
    New-Item -ItemType Directory -Force -Path (Join-Path $temp 'src') | Out-Null
    New-Item -ItemType Directory -Force -Path (Join-Path $temp 'skills/schedule-crons/scripts') | Out-Null
    Set-Content (Join-Path $temp 'skills/schedule-crons/scripts/reconcile_launchd.py') ''
    Set-Content (Join-Path $temp 'src/install-cron-runner-task.ps1') 'param($ReconcileScript); Set-Content (Join-Path $PSScriptRoot "received.txt") $ReconcileScript'
    Install-WindowsSchedules $temp
    $receivedReconciler = (Get-Content (Join-Path $temp 'src/received.txt') -Raw).Trim()
    if ($receivedReconciler -ne (Join-Path $temp 'skills/schedule-crons/scripts/reconcile_launchd.py')) {
        throw 'Startup did not delegate to the installer with the skill capability'
    }
    Install-WindowsSchedules $temp $true
    if (Get-Content (Join-Path $temp 'src/received.txt') -Raw) { throw 'Schedules moved although the session keeps them' }
    $coreCheck = $startupTree.Find({ param($node)
        $node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq 'Test-CoreRunning'
    }, $false)
    . ([scriptblock]::Create($coreCheck.Extent.Text))
    function Get-CimInstance { [CmdletBinding()] param($ClassName) $processes }
    $processes = @(@{ CommandLine = $null }, @{ CommandLine = 'claude.exe --print' })
    if (Test-CoreRunning) { throw 'Another Claude process was taken for the core' }
    $processes += @{ CommandLine = 'claude.exe --name sutando-core' }
    if (-not (Test-CoreRunning)) { throw 'A running core was not found; its schedules would run twice' }

    # A hidden console may use another code page. The wrapper must still find a non-English workspace.
    $workspace = Join-Path $temp '工作区'
    Copy-Item (Join-Path $repo 'src/cron-runner.ps1'), (Join-Path $repo 'src/workspace_default.ps1') (Join-Path $temp 'src')
    Set-Content (Join-Path $temp '.env') 'SUTANDO_TELEMETRY=0' -Encoding utf8NoBOM
    Set-Content (Join-Path $temp 'src/workspace_default.py') "def resolve_workspace():`n    return r'$workspace'" -Encoding utf8NoBOM
    Set-Content (Join-Path $temp 'src/cron-runner.py') "import os; print('已运行 telemetry', os.environ.get('SUTANDO_TELEMETRY'))" -Encoding utf8NoBOM
    $env:SUTANDO_TICK = Join-Path $temp 'src/cron-runner.ps1'
    $env:SUTANDO_TICK_PYTHON = (Get-Command python, python3 -ErrorAction SilentlyContinue | Select-Object -First 1).Source
    pwsh -NoProfile -NonInteractive -Command '[Console]::OutputEncoding = [Text.Encoding]::ASCII; & $env:SUTANDO_TICK -Python $env:SUTANDO_TICK_PYTHON; exit $LASTEXITCODE'
    $log = Join-Path $workspace 'logs/cron-runner.log'
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $log) -or (Get-Content -LiteralPath $log -Raw) -notlike '*已运行 telemetry 0*') {
        throw 'The tick lost a non-English workspace path, its output or a setting from .env'
    }
    Write-Output 'PASS: Windows scheduler install, migration order, quoting, idempotence, foreign-task and failure guards'
} finally {
    Remove-Item -LiteralPath $temp -Recurse -Force
}
