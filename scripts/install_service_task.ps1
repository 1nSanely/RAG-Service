$ErrorActionPreference = 'Stop'
$projectPath = Split-Path -Parent $PSScriptRoot
$pythonPath = Join-Path $projectPath '.venv\Scripts\pythonw.exe'
$runnerPath = Join-Path $PSScriptRoot 'run_service.py'
$logDirectory = Join-Path $projectPath 'data\logs'

if (-not (Test-Path -LiteralPath $pythonPath)) {
    throw 'The project pythonw.exe is missing. Create the virtual environment first.'
}

$hashAlgorithm = [Security.Cryptography.SHA256]::Create()
try {
    $projectHash = $hashAlgorithm.ComputeHash([Text.Encoding]::UTF8.GetBytes($projectPath.ToLowerInvariant()))
}
finally {
    $hashAlgorithm.Dispose()
}
$suffix = [BitConverter]::ToString($projectHash).Replace('-', '').Substring(0, 8)
$taskName = "RAGKnowledgeService-$suffix"
$identity = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$action = New-ScheduledTaskAction -Execute $pythonPath -Argument ('"{0}"' -f $runnerPath) -WorkingDirectory $projectPath
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $identity
$principal = New-ScheduledTaskPrincipal -UserId $identity -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) `
    -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries

Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger `
    -Principal $principal -Settings $settings -Description 'Run the local RAG knowledge service independently of terminal sessions.' -Force | Out-Null
New-Item -ItemType Directory -Path $logDirectory -Force | Out-Null
$taskName | Set-Content -LiteralPath (Join-Path $logDirectory 'service-task.txt') -Encoding ASCII
Start-ScheduledTask -TaskName $taskName
Write-Output "Scheduled service task installed and started: $taskName"
