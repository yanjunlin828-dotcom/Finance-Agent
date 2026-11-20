param([Parameter(ValueFromRemainingArguments=$true)][string[]]$AgentArgs)
$ErrorActionPreference = 'Stop'
$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$pythonPath = Join-Path $projectRoot '..\.runtime\baseline\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $pythonPath)) { throw 'Use the existing isolated project Python 3.11 environment.' }
if (-not $AgentArgs) { $AgentArgs = @('--help') }
Push-Location -LiteralPath $projectRoot
try {
    $env:PYTHONUTF8 = '1'
    & $pythonPath -B -m integrations.chatgpt_subscription @AgentArgs
    if ($LASTEXITCODE -ne 0) { throw ('Subscription adapter exited with code ' + $LASTEXITCODE) }
} finally { Pop-Location }
