param([string]$Exe = (Join-Path $PSScriptRoot 'dist\ClaudeGlobalSetup.exe'))

$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8

Add-Type @"
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using System.Text;

public static class CgsWindows {
    private delegate bool EnumProc(IntPtr hwnd, IntPtr state);
    [DllImport("user32.dll")] private static extern bool EnumWindows(EnumProc callback, IntPtr state);
    [DllImport("user32.dll")] private static extern uint GetWindowThreadProcessId(IntPtr hwnd, out uint pid);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] private static extern int GetWindowText(IntPtr hwnd, StringBuilder text, int count);
    [DllImport("user32.dll", SetLastError = true)] public static extern bool PostMessage(IntPtr hwnd, uint msg, IntPtr wParam, IntPtr lParam);

    public static Dictionary<IntPtr, string> Titles(uint[] pids) {
        var windows = new Dictionary<IntPtr, string>();
        EnumWindows((hwnd, state) => {
            uint pid;
            GetWindowThreadProcessId(hwnd, out pid);
            if (Array.IndexOf(pids, pid) >= 0) {
                var text = new StringBuilder(256);
                if (GetWindowText(hwnd, text, text.Capacity) > 0)
                    windows.Add(hwnd, text.ToString());
            }
            return true;
        }, IntPtr.Zero);
        return windows;
    }
}
"@

$Exe = (Resolve-Path -LiteralPath $Exe).Path
$appName = [IO.Path]::GetFileName($Exe)
$tempRoot = (Resolve-Path -LiteralPath ([IO.Path]::GetTempPath())).Path.TrimEnd([IO.Path]::DirectorySeparatorChar)
$testRoot = Join-Path $tempRoot ('cgs-close-' + [guid]::NewGuid().ToString('N'))

function Get-TestProcesses {
    $rows = Get-CimInstance Win32_Process -Filter "Name = '$appName' OR Name = 'msedgewebview2.exe'"
    foreach ($row in $rows | Where-Object { $_.ExecutablePath -eq $testExe }) {
        $owned[[int]$row.ProcessId] = $row
    }
    # 保留已发现的 PID 与创建时间，父进程先退出也能继续追踪子进程。
    foreach ($row in $rows | Where-Object Name -eq 'msedgewebview2.exe') {
        if ($row.CommandLine -and $row.CommandLine.IndexOf($profileDir, [StringComparison]::OrdinalIgnoreCase) -ge 0) {
            $owned[[int]$row.ProcessId] = $row
        }
    }
    foreach ($row in $rows) {
        $previous = $owned[[int]$row.ProcessId]
        if ($null -ne $previous -and $previous.CreationDate -eq $row.CreationDate) { $row }
    }
}

function Invoke-Page([string]$socketUrl, [string]$expression) {
    $socket = [Net.WebSockets.ClientWebSocket]::new()
    $timeout = [Threading.CancellationTokenSource]::new(3000)
    $response = [IO.MemoryStream]::new()
    try {
        [void]$socket.ConnectAsync([uri]$socketUrl, $timeout.Token).GetAwaiter().GetResult()
        $command = @{ id = 1; method = 'Runtime.evaluate'; params = @{ expression = $expression; returnByValue = $true } }
        $bytes = [Text.Encoding]::UTF8.GetBytes(($command | ConvertTo-Json -Compress))
        [void]$socket.SendAsync([ArraySegment[byte]]::new($bytes), [Net.WebSockets.WebSocketMessageType]::Text, $true, $timeout.Token).GetAwaiter().GetResult()
        $buffer = [byte[]]::new(4096)
        do {
            $result = $socket.ReceiveAsync([ArraySegment[byte]]::new($buffer), $timeout.Token).GetAwaiter().GetResult()
            if ($result.MessageType -eq [Net.WebSockets.WebSocketMessageType]::Close) { throw 'WebView2 已关闭调试连接' }
            $response.Write($buffer, 0, $result.Count)
        } until ($result.EndOfMessage)
        $reply = [Text.Encoding]::UTF8.GetString($response.ToArray()) | ConvertFrom-Json
        if ($reply.error -or $reply.result.exceptionDetails) { throw '执行页面测试失败' }
        return $reply.result.result.value
    } finally {
        $socket.Dispose()
        $timeout.Dispose()
        $response.Dispose()
    }
}

function Invoke-CloseCase([string]$case) {
    $dir = New-Item -ItemType Directory -Path (Join-Path $testRoot $case)
    $testExe = Join-Path $dir.FullName $appName
    $profileDir = Join-Path $dir.FullName 'webview'
    $urlFile = Join-Path $dir.FullName 'url.txt'
    $userDir = New-Item -ItemType Directory -Path (Join-Path $dir.FullName 'home')
    $owned = @{}
    Copy-Item -LiteralPath $Exe -Destination $testExe
    if ($case -eq 'button') {
        $setup = Join-Path $userDir.FullName '.claude\global-memory'
        New-Item -ItemType Directory -Path $setup | Out-Null
        '{}' | Set-Content -LiteralPath (Join-Path $setup '.config.json') -Encoding Ascii
    }
    $listener = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, 0)
    $listener.Start()
    $debugPort = $listener.LocalEndpoint.Port
    $listener.Stop()
    # 挂起自动更新检查，验证页面仍有请求在处理时也能关闭。
    $updates = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, 0)
    $updates.Start()
    $updatePort = $updates.LocalEndpoint.Port
    $before = @{}
    $overrides = @{
        USERPROFILE = $userDir.FullName
        CGS_WINDOW_HIDDEN = '1'
        CGS_URL_FILE = $urlFile
        CGS_UPDATE_MANIFEST = "http://127.0.0.1:$updatePort/latest.json"
        WEBVIEW2_USER_DATA_FOLDER = $profileDir
        WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS = "--remote-debugging-port=$debugPort --remote-debugging-address=127.0.0.1"
    }

    try {
        foreach ($entry in $overrides.GetEnumerator()) {
            $before[$entry.Key] = [Environment]::GetEnvironmentVariable($entry.Key, 'Process')
            [Environment]::SetEnvironmentVariable($entry.Key, $entry.Value, 'Process')
        }
        $process = Start-Process -FilePath $testExe -WindowStyle Hidden -PassThru
    } catch {
        $updates.Stop()
        throw
    } finally {
        foreach ($entry in $before.GetEnumerator()) {
            [Environment]::SetEnvironmentVariable($entry.Key, $entry.Value, 'Process')
        }
    }

    try {
        $start = [Diagnostics.Stopwatch]::StartNew()
        $hwnd = [IntPtr]::Zero
        do {
            if ($process.HasExited) { throw "窗口启动时程序已退出，退出码 $($process.ExitCode)" }
            $live = @(Get-TestProcesses)
            $pids = [uint32[]]@($live | Where-Object Name -eq $appName | ForEach-Object ProcessId)
            $views = @($live | Where-Object Name -eq 'msedgewebview2.exe')
            $titles = [CgsWindows]::Titles($pids)
            foreach ($entry in $titles.GetEnumerator()) {
                if ($entry.Value -eq 'Claude 全局设置') { $hwnd = $entry.Key }
            }
            if ($hwnd -ne [IntPtr]::Zero -and $views.Count -gt 0 -and (Test-Path -LiteralPath $urlFile)) {
                $url = [uri](Get-Content -Raw -LiteralPath $urlFile)
                try {
                    $target = Invoke-RestMethod -Uri "http://127.0.0.1:$debugPort/json/list" -TimeoutSec 1 |
                        Where-Object { $_.url -eq $url.AbsoluteUri } | Select-Object -First 1
                    if ($target) {
                        $ready = Invoke-Page $target.webSocketDebuggerUrl "typeof S !== 'undefined' && !!S && (document.querySelector('#panel').hidden ? 'wizard' : 'panel')"
                        if ($ready) { break }
                    }
                } catch {}
            }
            Start-Sleep -Milliseconds 120
        } while ($start.Elapsed.TotalSeconds -lt 25)
        $expectedPage = if ($case -eq 'caption') { 'wizard' } else { 'panel' }
        if ($ready -ne $expectedPage) {
            throw "独立窗口未就绪。程序 PID：$($pids -join ', ')；窗口标题：$($titles.Values -join ', ')；WebView2：$($views.Count)；页面：$ready"
        }

        $requestWait = [Diagnostics.Stopwatch]::StartNew()
        while (!$updates.Pending() -and $requestWait.Elapsed.TotalSeconds -lt 3) {
            Start-Sleep -Milliseconds 50
        }
        if (!$updates.Pending()) { throw '未捕获页面的更新检查请求' }

        $closing = [Diagnostics.Stopwatch]::StartNew()
        if ($case -eq 'caption') {
            # WM_SYSCOMMAND / SC_CLOSE 走与标题栏 × 相同的关闭路径。
            if (![CgsWindows]::PostMessage($hwnd, 0x0112, [IntPtr]0xF060, [IntPtr]::Zero)) {
                throw "发送 SC_CLOSE 失败，Win32 错误 $([Runtime.InteropServices.Marshal]::GetLastWin32Error())"
            }
        } else {
            $queued = Invoke-Page $target.webSocketDebuggerUrl "setTimeout(() => document.querySelector('#quit').click(), 100); true"
            if (!$queued) { throw '未触发页面中的完成并关闭按钮' }
        }

        $appExit = $null
        $viewExit = $null
        do {
            $remaining = @(Get-TestProcesses)
            if ($null -eq $appExit -and $process.HasExited) { $appExit = $closing.Elapsed.TotalSeconds }
            if ($null -eq $viewExit -and !($remaining | Where-Object Name -eq 'msedgewebview2.exe')) {
                $viewExit = $closing.Elapsed.TotalSeconds
            }
            if ($remaining.Count -eq 0 -and $process.HasExited) { break }
            Start-Sleep -Milliseconds 100
        } while ($closing.Elapsed.TotalSeconds -lt 8)
        if ($remaining.Count -or !$process.HasExited) {
            throw "关闭后仍有残留：$(($remaining | ForEach-Object { "$($_.Name)[$($_.ProcessId)]" }) -join ', ')"
        }
        if ($process.ExitCode -ne 0) { throw "退出码 $($process.ExitCode)" }
        try {
            $client = [Net.Sockets.TcpClient]::new('127.0.0.1', $url.Port)
            $client.Dispose()
            throw '关闭后本地服务仍接受连接'
        } catch [Net.Sockets.SocketException] {
            if ($_.Exception.SocketErrorCode -ne [Net.Sockets.SocketError]::ConnectionRefused) { throw }
        }
        $label = if ($case -eq 'caption') { '标题栏 ×' } else { '页面按钮「完成并关闭」' }
        Write-Host ('{0}：程序 {1} 个及 WebView2 {2} 个全部退出，程序用时 {3:N2} 秒，WebView2 用时 {4:N2} 秒，本地端口已关闭' -f $label, $pids.Count, $views.Count, $appExit, $viewExit)
    } finally {
        foreach ($row in @(Get-TestProcesses)) {
            Stop-Process -Id $row.ProcessId -Force -ErrorAction SilentlyContinue
        }
        $updates.Stop()
        $process.Dispose()
    }
}

New-Item -ItemType Directory -Path $testRoot | Out-Null
try {
    Invoke-CloseCase 'caption'
    Invoke-CloseCase 'button'
} finally {
    $resolved = (Resolve-Path -LiteralPath $testRoot).Path
    if ((Split-Path -Parent $resolved) -eq $tempRoot -and (Split-Path -Leaf $resolved) -match '^cgs-close-[0-9a-f]{32}$') {
        Remove-Item -LiteralPath $resolved -Recurse -Force
    }
}
