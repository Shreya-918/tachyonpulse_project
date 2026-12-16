# Start the chaos target with the project venv (falls back to `python` on PATH).
#
#   .\targets\chaos_app\run.ps1
#   .\targets\chaos_app\run.ps1 -Port 8011 -Variant slow
#   .\targets\chaos_app\run.ps1 -NoWorkers
param(
    [int]$Port = 8011,
    [ValidateSet("normal", "slow")]
    [string]$Variant = "normal",
    [switch]$NoWorkers
)

$here = $PSScriptRoot
$root = Resolve-Path (Join-Path $here "..\..")
$venvPython = Join-Path $root ".venv\Scripts\python.exe"
$python = if (Test-Path $venvPython) { $venvPython } else { "python" }

$cliArgs = @((Join-Path $here "run.py"), "--port", "$Port", "--variant", $Variant)
if ($NoWorkers) {
    $cliArgs += "--no-workers"
}

& $python @cliArgs
