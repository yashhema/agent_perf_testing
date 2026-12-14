<#
.SYNOPSIS
  READ-ONLY diagnostic for "emulator stopped answering HTTP" on a Windows target
  (e.g. baseline run failed with httpx.ReadTimeout on stop_test / destroy_pool,
  and `curl http://<target>:8080/health` times out).

.DESCRIPTION
  Collects, without changing anything (does NOT kill java, restart services,
  or touch firewall):
    1. java process(es): PID, start time, working set, private bytes, CPU, threads, Responding
    2. who owns / listens on the emulator port (default 8080)
    3. local health probe (127.0.0.1) -> separates "java hung" from "remote traffic blocked"
    4. memory pressure: RAM, free RAM, free commit, pagefile, Pages/sec
    5. top 15 processes by memory (are agents eating the OS reserve?)
    6. emulator dir (found via emulator.jar on D:\ / C:\), -Xmx from run_emulator.bat,
       OutOfMemory / Exception lines, log tails, latest stats files (copies logs)
    7. optional Java thread dump via jcmd (only if a JDK is present)
    8. Windows Firewall + recent System/Application errors around the hang
  Everything is written to an output folder + zipped. Collect this BEFORE the
  next run - the next run reverts the VM to its snapshot and erases the evidence.

.PARAMETER ComputerName
  Optional. One or more targets to run against remotely via Invoke-Command
  (WinRM). Omit to run on the local machine (e.g. inside an RDP session).

.PARAMETER Credential
  Optional credential for -ComputerName (e.g. Get-Credential GIOLAB\ak1svc231).

.PARAMETER Port
  Emulator HTTP port. Default 8080.

.PARAMETER OutDir
  Where results are written. Default C:\Windows\Temp\emulator_hang_<host>_<timestamp>.
  With -ComputerName, the per-host report text is also saved locally.

.PARAMETER NoThreadDump
  Skip the jcmd thread dump.

.EXAMPLE
  # On the target (RDP, elevated PowerShell):
  powershell -ExecutionPolicy Bypass -File .\diagnose_emulator_hang.ps1

.EXAMPLE
  # From a Windows box with WinRM access to both targets:
  .\diagnose_emulator_hang.ps1 -ComputerName 10.200.157.166,10.200.157.178 -Credential (Get-Credential)
#>
[CmdletBinding()]
param(
    [string[]]$ComputerName,
    [pscredential]$Credential,
    [int]$Port = 8080,
    [string]$OutDir,
    [switch]$NoThreadDump
)

$collector = {
    param([int]$Port, [string]$OutDir, [bool]$NoThreadDump)

    $ErrorActionPreference = 'Continue'
    $stamp = Get-Date -Format 'yyyyMMdd_HHmmss'
    if (-not $OutDir) { $OutDir = "C:\Windows\Temp\emulator_hang_$($env:COMPUTERNAME)_$stamp" }
    New-Item -ItemType Directory -Force -Path $OutDir | Out-Null
    $report = Join-Path $OutDir 'report.txt'
    $verdict = New-Object System.Collections.Generic.List[string]

    function Out-Section([string]$title) {
        $line = "`r`n==== $title " + ('=' * [math]::Max(3, 70 - $title.Length))
        $line | Tee-Object -FilePath $report -Append
    }
    # Buffer the whole pipeline, then format once (Format-Table emits several
    # formatting objects that must reach Out-String in a single call).
    function Out-Rep {
        begin { $buf = New-Object System.Collections.Generic.List[object] }
        process { $buf.Add($_) }
        end { $buf | Out-String -Width 250 | Tee-Object -FilePath $report -Append }
    }

    "Emulator hang diagnostic  host=$($env:COMPUTERNAME)  time=$(Get-Date -Format s)  port=$Port" |
        Tee-Object -FilePath $report

    # ---- 1. java processes ----
    Out-Section '1. java process(es)'
    $javas = @(Get-Process java, javaw -ErrorAction SilentlyContinue)
    if ($javas.Count -eq 0) {
        'NO java process running' | Out-Rep
        $verdict.Add('Emulator java process is NOT running (died). See emulator_err.log tail.')
    } else {
        $javas | Select-Object Id, Name, StartTime,
            @{n='WS_GB';e={[math]::Round($_.WS/1GB,2)}},
            @{n='Private_GB';e={[math]::Round($_.PM/1GB,2)}},
            @{n='CPU_s';e={[math]::Round($_.CPU)}},
            @{n='Threads';e={$_.Threads.Count}},
            Responding | Format-Table -AutoSize | Out-Rep
        foreach ($j in $javas) {
            try {
                $cl = (Get-CimInstance Win32_Process -Filter "ProcessId=$($j.Id)").CommandLine
                "PID $($j.Id) cmdline: $cl" | Out-Rep
            } catch {}
        }
    }

    # ---- 2. port owner ----
    Out-Section "2. TCP port $Port"
    $conns = @(Get-NetTCPConnection -LocalPort $Port -ErrorAction SilentlyContinue)
    if ($conns.Count -eq 0) {
        "Nothing bound to port $Port" | Out-Rep
        $verdict.Add("Nothing listens on $Port -> emulator not serving.")
    } else {
        $conns | Select-Object State, LocalAddress, OwningProcess, RemoteAddress, RemotePort |
            Sort-Object State | Format-Table -AutoSize | Out-Rep
        $owners = $conns | Where-Object State -eq 'Listen' | Select-Object -Expand OwningProcess -Unique
        foreach ($o in $owners) {
            $p = Get-Process -Id $o -ErrorAction SilentlyContinue
            "Listener PID $o = $($p.Name)" | Out-Rep
        }
        $est = @($conns | Where-Object State -in 'Established','CloseWait').Count
        "Established/CloseWait connections: $est (many CloseWait = server threads stuck)" | Out-Rep
    }

    # ---- 3. local health ----
    Out-Section '3. local health probe (127.0.0.1)'
    $localOk = $false
    try {
        $sw = [Diagnostics.Stopwatch]::StartNew()
        $r = Invoke-WebRequest "http://127.0.0.1:$Port/health" -UseBasicParsing -TimeoutSec 15
        "OK in $($sw.ElapsedMilliseconds) ms: $($r.Content)" | Out-Rep
        $localOk = $true
    } catch {
        "LOCAL health FAILED: $($_.Exception.Message)" | Out-Rep
    }
    if ($localOk) {
        $verdict.Add('Emulator answers LOCALLY but not remotely -> traffic to the port is being blocked (firewall / EDR). See section 8.')
    } elseif ($javas.Count -gt 0) {
        $verdict.Add('Java is running but does NOT answer locally -> emulator JVM is hung (see memory / OOM / thread dump).')
    }

    # ---- 4. memory pressure ----
    Out-Section '4. memory pressure'
    $os = Get-CimInstance Win32_OperatingSystem
    $ramGb = [math]::Round($os.TotalVisibleMemorySize/1MB,2)
    $freeGb = [math]::Round($os.FreePhysicalMemory/1MB,2)
    $commitTotGb = [math]::Round($os.TotalVirtualMemorySize/1MB,2)
    $commitFreeGb = [math]::Round($os.FreeVirtualMemory/1MB,2)
    [pscustomobject]@{ RAM_GB=$ramGb; FreeRAM_GB=$freeGb; CommitLimit_GB=$commitTotGb; FreeCommit_GB=$commitFreeGb } |
        Format-Table -AutoSize | Out-Rep
    Get-CimInstance Win32_PageFileUsage -ErrorAction SilentlyContinue |
        Select-Object Name, AllocatedBaseSize, CurrentUsage, PeakUsage | Format-Table -AutoSize | Out-Rep
    $pps = $null
    try {
        $c = Get-Counter '\Memory\Pages/sec','\Memory\Available MBytes','\Memory\% Committed Bytes In Use' -SampleInterval 2 -MaxSamples 5
        $c.CounterSamples | Group-Object Path | ForEach-Object {
            [pscustomobject]@{ Counter=$_.Name; Avg=[math]::Round(($_.Group | Measure-Object CookedValue -Average).Average,1) }
        } | Format-Table -AutoSize | Out-Rep
        $pps = ($c.CounterSamples | Where-Object Path -like '*pages/sec' | Measure-Object CookedValue -Average).Average
    } catch { "Get-Counter failed: $($_.Exception.Message)" | Out-Rep }
    if ($freeGb -lt 1 -or ($pps -and $pps -gt 1000)) {
        $verdict.Add("MEMORY PRESSURE: free RAM $freeGb GB, Pages/sec ~$([math]::Round($pps)) -> JVM likely paged out (supports 'heap = RAM-2GB too big with agents').")
    }

    # ---- 5. top memory users ----
    Out-Section '5. top 15 processes by working set'
    Get-Process | Sort-Object WS -Descending | Select-Object -First 15 Name, Id,
        @{n='WS_MB';e={[math]::Round($_.WS/1MB)}}, @{n='Private_MB';e={[math]::Round($_.PM/1MB)}} |
        Format-Table -AutoSize | Out-Rep

    # ---- 6. emulator dir + logs ----
    Out-Section '6. emulator directory + logs'
    $emuDir = $null
    foreach ($root in 'D:\', 'C:\') {
        if (-not (Test-Path $root)) { continue }
        if (Test-Path (Join-Path $root 'emulator.jar')) { $emuDir = $root.TrimEnd('\'); break }
        $hit = Get-ChildItem $root -Directory -ErrorAction SilentlyContinue |
               Where-Object { Test-Path (Join-Path $_.FullName 'emulator.jar') } | Select-Object -First 1
        if ($hit) { $emuDir = $hit.FullName; break }
    }
    if (-not $emuDir) {
        'emulator.jar not found under D:\ or C:\ (top level)' | Out-Rep
    } else {
        "Emulator dir: $emuDir" | Out-Rep
        $bat = Join-Path $emuDir 'run_emulator.bat'
        if (Test-Path $bat) {
            $xmx = Select-String -Path $bat -Pattern '-Xmx(\d+)m' | Select-Object -First 1
            if ($xmx) {
                $heapGb = [math]::Round([int]$xmx.Matches[0].Groups[1].Value / 1024, 2)
                "JVM -Xmx = $heapGb GB  (RAM $ramGb GB -> OS+agents reserve ~$([math]::Round($ramGb-$heapGb,2)) GB)" | Out-Rep
            }
        }
        $logDir = Join-Path $OutDir 'emulator_logs'
        New-Item -ItemType Directory -Force -Path $logDir | Out-Null
        foreach ($lf in 'emulator.log', 'emulator_err.log') {
            $p = Join-Path $emuDir $lf
            if (Test-Path $p) {
                Copy-Item $p $logDir -ErrorAction SilentlyContinue
                $fi = Get-Item $p
                "--- $lf  ($([math]::Round($fi.Length/1KB)) KB, last write $($fi.LastWriteTime)) ---" | Out-Rep
                $hits = Select-String -Path $p -Pattern 'OutOfMemory|GC overhead|Java heap space|Exception|FATAL|SEVERE|ERROR' -ErrorAction SilentlyContinue
                "matches for OOM/Exception/ERROR: $(@($hits).Count) (last 30 shown)" | Out-Rep
                $hits | Select-Object -Last 30 | ForEach-Object { "  L$($_.LineNumber): $($_.Line)" } | Out-Rep
                if (@($hits | Where-Object Line -match 'OutOfMemory|Java heap space|GC overhead').Count -gt 0) {
                    $verdict.Add("OutOfMemoryError found in $lf -> JVM heap exhausted (pool + load too big).")
                }
                "--- tail 40 of $lf ---" | Out-Rep
                Get-Content $p -Tail 40 -ErrorAction SilentlyContinue | Out-Rep
            } else { "$lf not present" | Out-Rep }
        }
        # Rotated logs from earlier starts, JVM GC logs, per-sample stats journal
        foreach ($pat in @('emulator_prev_*.log', 'emulator_err_prev_*.log', 'gc_*.log*')) {
            Get-ChildItem $emuDir -Filter $pat -ErrorAction SilentlyContinue |
                Sort-Object LastWriteTime -Descending | Select-Object -First 10 |
                ForEach-Object { Copy-Item $_.FullName $logDir -ErrorAction SilentlyContinue; "copied $($_.Name) ($([math]::Round($_.Length/1KB)) KB, $($_.LastWriteTime))" | Out-Rep }
        }
        $journals = Get-ChildItem (Join-Path $emuDir 'stats') -Filter '*_samples.jsonl' -ErrorAction SilentlyContinue |
            Sort-Object LastWriteTime -Descending | Select-Object -First 3
        foreach ($jf in $journals) {
            Copy-Item $jf.FullName $logDir -ErrorAction SilentlyContinue
            "--- stats journal $($jf.Name) (last write $($jf.LastWriteTime)) - last 3 lines ---" | Out-Rep
            Get-Content $jf.FullName -Tail 3 -ErrorAction SilentlyContinue | ForEach-Object { $_.Substring(0, [math]::Min(300, $_.Length)) } | Out-Rep
        }
        # hs_err crash files
        Get-ChildItem $emuDir -Filter 'hs_err_pid*.log' -ErrorAction SilentlyContinue | ForEach-Object {
            "JVM CRASH FILE: $($_.FullName) ($($_.LastWriteTime))" | Out-Rep
            Copy-Item $_.FullName $logDir -ErrorAction SilentlyContinue
            $verdict.Add("JVM crash file $($_.Name) present.")
        }
        $statsDir = Join-Path $emuDir 'stats'
        if (Test-Path $statsDir) {
            '--- latest stats files ---' | Out-Rep
            Get-ChildItem $statsDir -ErrorAction SilentlyContinue | Sort-Object LastWriteTime |
                Select-Object -Last 5 Name, Length, LastWriteTime | Format-Table -AutoSize | Out-Rep
        }
    }

    # ---- 7. thread dump ----
    Out-Section '7. java thread dump (jcmd)'
    if ($NoThreadDump) { 'skipped (-NoThreadDump)' | Out-Rep }
    elseif ($javas.Count -eq 0) { 'no java process' | Out-Rep }
    else {
        $jcmd = $null
        foreach ($j in $javas) {
            try {
                if ($j.Path) {
                    $cand = Join-Path (Split-Path $j.Path) 'jcmd.exe'
                    if (Test-Path $cand) { $jcmd = $cand; break }
                }
            } catch {}
        }
        if (-not $jcmd) { $g = Get-Command jcmd.exe -ErrorAction SilentlyContinue; if ($g) { $jcmd = $g.Source } }
        if (-not $jcmd) {
            'jcmd.exe not found (JRE only) - no thread dump' | Out-Rep
        } else {
            foreach ($j in $javas) {
                $td = Join-Path $OutDir "threads_pid$($j.Id).txt"
                $job = Start-Job -ScriptBlock { param($e,$id) & $e $id Thread.print 2>&1 } -ArgumentList $jcmd, $j.Id
                if (Wait-Job $job -Timeout 60) {
                    Receive-Job $job | Set-Content -Path $td -Encoding UTF8
                    "thread dump PID $($j.Id) -> $td" | Out-Rep
                    $heap = Start-Job -ScriptBlock { param($e,$id) & $e $id GC.heap_info 2>&1 } -ArgumentList $jcmd, $j.Id
                    if (Wait-Job $heap -Timeout 30) { Receive-Job $heap | Out-Rep } else { 'GC.heap_info timed out' | Out-Rep; Stop-Job $heap }
                } else {
                    Stop-Job $job
                    "jcmd Thread.print timed out after 60s for PID $($j.Id) (JVM itself unresponsive - consistent with paging / stop-the-world GC)" | Out-Rep
                }
                Remove-Job $job -Force -ErrorAction SilentlyContinue
            }
        }
    }

    # ---- 8. firewall + event log ----
    Out-Section "8. firewall rules for $Port + recent errors"
    try {
        Get-NetFirewallProfile | Select-Object Name, Enabled, DefaultInboundAction | Format-Table -AutoSize | Out-Rep
        Get-NetFirewallPortFilter -ErrorAction SilentlyContinue | Where-Object LocalPort -eq "$Port" |
            Get-NetFirewallRule -ErrorAction SilentlyContinue |
            Select-Object DisplayName, Enabled, Direction, Action | Format-Table -AutoSize | Out-Rep
    } catch { "firewall query failed: $($_.Exception.Message)" | Out-Rep }
    $since = (Get-Date).AddHours(-12)
    foreach ($log in 'System', 'Application') {
        "--- $log errors/warnings last 12h (max 25) ---" | Out-Rep
        Get-WinEvent -FilterHashtable @{LogName=$log; Level=1,2,3; StartTime=$since} -MaxEvents 25 -ErrorAction SilentlyContinue |
            Select-Object TimeCreated, Id, ProviderName,
                @{n='Msg';e={ ($_.Message -split "`n")[0].Trim() }} |
            Format-Table -AutoSize -Wrap | Out-Rep
    }
    # Resource-Exhaustion-Detector (low virtual memory) events
    $red = Get-WinEvent -FilterHashtable @{LogName='System'; ProviderName='Microsoft-Windows-Resource-Exhaustion-Detector'; StartTime=$since} -ErrorAction SilentlyContinue
    if ($red) {
        "LOW-MEMORY events (Resource-Exhaustion-Detector): $(@($red).Count)" | Out-Rep
        $red | Select-Object -First 5 TimeCreated, Message | Format-List | Out-Rep
        $verdict.Add("Windows logged $(@($red).Count) low-virtual-memory event(s) in the last 12h.")
    }

    # ---- verdict + zip ----
    Out-Section 'VERDICT (heuristic)'
    if ($verdict.Count -eq 0) { $verdict.Add('No clear signal - read sections 3, 4, 6 and the thread dump.') }
    $verdict | ForEach-Object { " * $_" } | Out-Rep

    $zip = "$OutDir.zip"
    try {
        Compress-Archive -Path "$OutDir\*" -DestinationPath $zip -Force
        "`r`nResults: $OutDir`r`nZip:     $zip" | Out-Rep
    } catch { "`r`nResults: $OutDir (zip failed: $($_.Exception.Message))" | Out-Rep }
}

if ($ComputerName) {
    foreach ($cn in $ComputerName) {
        Write-Host "`n######## $cn ########" -ForegroundColor Cyan
        $icArgs = @{ ComputerName = $cn; ScriptBlock = $collector; ArgumentList = @($Port, $OutDir, [bool]$NoThreadDump) }
        if ($Credential) { $icArgs.Credential = $Credential }
        try {
            $out = Invoke-Command @icArgs -ErrorAction Stop
            $local = Join-Path (Get-Location) ("emulator_hang_{0}_{1}.txt" -f ($cn -replace '[^\w\.-]','_'), (Get-Date -Format 'yyyyMMdd_HHmmss'))
            $out | Out-String -Width 250 | Set-Content -Path $local -Encoding UTF8
            Write-Host "Saved local copy: $local (full folder + zip stays on $cn under C:\Windows\Temp)"
        } catch {
            Write-Host "FAILED on ${cn}: $($_.Exception.Message)" -ForegroundColor Red
        }
    }
} else {
    & $collector $Port $OutDir ([bool]$NoThreadDump)
}
