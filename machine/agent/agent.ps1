# Runs inside the Windows cloud computer, in the worker's own session.
# Reports the app in front, its window title and how long the keyboard and
# mouse have been still. It does not read keystrokes or take screenshots.
# Keep this file plain ASCII: Windows PowerShell 5.1 misreads other text.

$ErrorActionPreference = 'Stop'
$SampleSeconds = 5
$SendSeconds = 15
$MaxWaiting = 120

[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$folder = Split-Path -Parent $MyInvocation.MyCommand.Path
$config = [IO.File]::ReadAllText((Join-Path $folder 'config.json')) | ConvertFrom-Json

# Only one copy per signed-in session.
$firstCopy = $false
$mutex = New-Object System.Threading.Mutex($true, 'Local\MachineAgent', [ref]$firstCopy)
if (-not $firstCopy) { exit 0 }

Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
using System.Text;

public static class MachineScreen
{
    [StructLayout(LayoutKind.Sequential)]
    struct LastInput { public uint Size; public uint Time; }

    [DllImport("user32.dll")]
    static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    static extern int GetWindowText(IntPtr window, StringBuilder text, int max);
    [DllImport("user32.dll")]
    static extern uint GetWindowThreadProcessId(IntPtr window, out uint processId);
    [DllImport("user32.dll")]
    static extern bool GetLastInputInfo(ref LastInput info);

    public static IntPtr Window() { return GetForegroundWindow(); }

    public static string Title(IntPtr window)
    {
        StringBuilder text = new StringBuilder(512);
        GetWindowText(window, text, text.Capacity);
        return text.ToString();
    }

    public static int ProcessId(IntPtr window)
    {
        uint id;
        GetWindowThreadProcessId(window, out id);
        return (int)id;
    }

    public static int IdleSeconds()
    {
        LastInput info = new LastInput();
        info.Size = (uint)Marshal.SizeOf(info);
        if (!GetLastInputInfo(ref info)) return 0;
        return (int)(unchecked((uint)Environment.TickCount - info.Time) / 1000);
    }
}
'@

function Get-Sample {
    $app = ''
    $title = ''
    $window = [MachineScreen]::Window()
    if ($window -ne [IntPtr]::Zero) {
        $title = [MachineScreen]::Title($window)
        try { $app = (Get-Process -Id ([MachineScreen]::ProcessId($window))).ProcessName } catch { }
    }
    return @{ app = $app; title = $title; idle = [MachineScreen]::IdleSeconds() }
}

$clock = [Diagnostics.Stopwatch]::StartNew()
$waiting = New-Object System.Collections.ArrayList
$lastSend = 0

while ($true) {
    try {
        $sample = Get-Sample
        $sample.at = $clock.Elapsed.TotalSeconds
        [void]$waiting.Add($sample)
        while ($waiting.Count -gt $MaxWaiting) { $waiting.RemoveAt(0) }

        if (($clock.Elapsed.TotalSeconds - $lastSend) -ge $SendSeconds) {
            $lastSend = $clock.Elapsed.TotalSeconds
            # Send ages, not times, so a wrong clock in this computer does not matter.
            $samples = @($waiting | ForEach-Object {
                @{
                    app = $_.app
                    title = $_.title
                    idle = $_.idle
                    age = [Math]::Round($clock.Elapsed.TotalSeconds - $_.at, 1)
                }
            })
            $json = @{ samples = $samples } | ConvertTo-Json -Depth 4 -Compress
            Invoke-WebRequest -UseBasicParsing -Method Post -Uri ($config.server + '/api/agent/report/') `
                -Headers @{ 'X-Agent-Desktop' = $config.desktop; 'X-Agent-Token' = $config.token } `
                -ContentType 'application/json; charset=utf-8' `
                -Body ([Text.Encoding]::UTF8.GetBytes($json)) -TimeoutSec 10 | Out-Null
            $waiting.Clear()
        }
    } catch {
        # Network or website is down: keep the samples and try again next time.
    }
    Start-Sleep -Seconds $SampleSeconds
}
