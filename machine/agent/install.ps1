$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
try {
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    $server = '__SERVER__'
    $desktop = '__DESKTOP__'
    $token = '__TOKEN__'
    $task = 'MachineAgent'
    $folder = Join-Path $env:ProgramData $task
    New-Item -ItemType Directory -Path $folder -Force | Out-Null

    $new = Join-Path $folder 'agent.new'
    Invoke-WebRequest -UseBasicParsing -Uri "$server/api/agent/script/" -OutFile $new -TimeoutSec 30 `
        -Headers @{ 'X-Agent-Desktop' = $desktop; 'X-Agent-Token' = $token }

    Stop-ScheduledTask -TaskName $task -ErrorAction SilentlyContinue
    Move-Item -Path $new -Destination (Join-Path $folder 'agent.ps1') -Force
    $config = @{ server = $server; desktop = $desktop; token = $token } | ConvertTo-Json
    [IO.File]::WriteAllText((Join-Path $folder 'config.json'), $config)
    icacls $folder /inheritance:r /grant '*S-1-5-18:(OI)(CI)F' '*S-1-5-32-544:(OI)(CI)F' '*S-1-5-32-545:(OI)(CI)RX' | Out-Null

    # Runs in the session of whoever is signed in. The one-minute trigger starts it again if it was closed.
    $run = '-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File "{0}\agent.ps1"' -f $folder
    $action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument $run
    $triggers = @(
        (New-ScheduledTaskTrigger -AtLogOn),
        (New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 1))
    )
    $who = New-ScheduledTaskPrincipal -GroupId 'S-1-5-32-545' -RunLevel Limited
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
        -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew
    Register-ScheduledTask -TaskName $task -Action $action -Trigger $triggers -Principal $who -Settings $settings -Force | Out-Null
    Start-ScheduledTask -TaskName $task
    Write-Output 'agent installed'
} catch {
    Write-Output ('agent failed: ' + $_.Exception.Message)
    exit 1
}
