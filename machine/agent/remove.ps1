$ErrorActionPreference = 'Stop'
try {
    $task = 'MachineAgent'
    if (Get-ScheduledTask -TaskName $task -ErrorAction SilentlyContinue) {
        Stop-ScheduledTask -TaskName $task
        Unregister-ScheduledTask -TaskName $task -Confirm:$false
    }
    $folder = Join-Path $env:ProgramData $task
    if (Test-Path $folder) { Remove-Item -Path $folder -Recurse -Force }
    Write-Output 'agent removed'
} catch {
    Write-Output ('agent failed: ' + $_.Exception.Message)
    exit 1
}
