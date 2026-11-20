param([Parameter(ValueFromRemainingArguments=$true)][string[]]$AgentArgs)
$ErrorActionPreference = 'Stop'
$projectRoot = $PSScriptRoot
$pythonPath = Join-Path $projectRoot '..\.runtime\baseline\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $pythonPath)) {
    $pythonPath = Join-Path $projectRoot '..\.runtime\baseline\python.exe'
}
if (-not (Test-Path -LiteralPath $pythonPath)) { throw 'Use the separately managed project Python 3.11 environment.' }
if (-not $AgentArgs) { $AgentArgs = @('--help') }
$env:PYTHONUTF8 = '1'
& $pythonPath -B (Join-Path $projectRoot 'agent.py') @AgentArgs
if ($LASTEXITCODE -ne 0) { throw ('Agent exited with code ' + $LASTEXITCODE) }
