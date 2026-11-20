$ErrorActionPreference = 'Stop'
$projectPath = Split-Path -Parent $PSScriptRoot
$pythonPath = Join-Path $projectPath '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $pythonPath)) {
    throw 'Project virtual environment is missing. Install the project dependencies first.'
}
& $pythonPath (Join-Path $PSScriptRoot 'start_service.py')
exit $LASTEXITCODE
