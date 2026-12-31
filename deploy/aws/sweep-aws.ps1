# bandcampfree label sweep, run on AWS and driven entirely from home.
#
# Why: from 2026-11-30 Bandcamp's CDN answered the home IP with a "Client Challenge"
# bot check on most mornings (both scheduled jobs exited 75, BLOCKED), while one curl
# from an AWS address got real JSON. The label sweep never logs in, so it can move;
# the collection sync uses Erik's cookies and stays home (weekly-sync.ps1).
#
# Every connection goes OUT from this machine - S3 uploads, EC2 start/stop, SSM
# send-command - and nothing on AWS ever connects in. One run:
#
#   1. export a manifest of the label directories on N: (bandcampsync/skeleton.py)
#   2. push labels.yaml, state.json, Gmail token/secret, the collision guard and the
#      manifest to s3://<bucket>/in/
#   3. start the instance, send deploy/aws/sweep-remote.sh through SSM, wait
#   4. pull s3://<bucket>/out/: new album files onto N:, deletions (renumbered tracks a
#      repair replaced), then state.json / state.status.json / token.json
#   5. log to sweep.log exactly as weekly-report.ps1 did, and stop the instance
#
# Same guards, stamp, report files and sweep.log lines as weekly-report.ps1, which stays
# on N: as the local fallback (its scheduled task is disabled, not deleted). Lines
# written by this script carry "[aws]".
#
# A finished run whose results were never pulled (this script died mid-pull, N: went
# away) is recovered at the start of the next run, before anything new is pushed - its
# state.json is the only record of what it downloaded.

[CmdletBinding()]
param(
    [double]$IntervalDays = 0.8,
    [double]$MaxGb = 15,
    [int]$KeepReports = 30,
    [switch]$Force,
    # Git ref the instance checks out. 'main' in production; a branch for testing.
    [string]$Branch = 'main',
    # Whole remote run (scan 90 + download 120 + setup). The task limit must exceed it.
    [int]$RunTimeoutMinutes = 240,
    [string]$Root = 'N:\bandcampfree',
    [string]$MediaDir = 'N:\Bandcamp (FLAC)',
    # Account-specific values live OUTSIDE this public repo, in $Root\aws-sweep.json:
    #   {"profile": "...", "region": "...", "instance_id": "i-...", "bucket": "..."}
    # Any of them can be overridden here, e.g. -AwsProfile personal for an SSO test run.
    [string]$AwsProfile = '',
    [string]$Region = '',
    [string]$InstanceId = '',
    [string]$Bucket = ''
)

$ErrorActionPreference = 'Stop'

$settingsFile = "$Root\aws-sweep.json"
if (Test-Path -LiteralPath $settingsFile -ErrorAction SilentlyContinue) {
    $settings = Get-Content -LiteralPath $settingsFile -Raw | ConvertFrom-Json
    if (-not $AwsProfile) { $AwsProfile = $settings.profile }
    if (-not $Region)     { $Region     = $settings.region }
    if (-not $InstanceId) { $InstanceId = $settings.instance_id }
    if (-not $Bucket)     { $Bucket     = $settings.bucket }
}

$Repo = 'C:\projects\bandcampsync'
$Uv   = 'C:\Program Files\uv\bin\uv.exe'
$ReportDir = "$Root\reports"
$StampFile = "$ReportDir\.last-success"
$LogFile   = "$ReportDir\sweep.log"
$LockFile  = "$Root\aws-sweep.lock"

$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'   # the aws CLI is Python too; titles are unicode

function Write-Log {
    param([string]$Message)
    $line = "{0}  [aws] {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Message
    # Host, not Output: functions below return values, and Write-Output would join them.
    Write-Host $line
    try { Add-Content -LiteralPath $LogFile -Value $line -ErrorAction Stop } catch {}
}

function Invoke-Aws {
    # Runs the aws CLI with this script's profile/region; returns stdout, throws on failure.
    $ErrorActionPreference = 'Continue'
    $out = & aws @args --profile $AwsProfile --region $Region 2>&1
    if ($LASTEXITCODE -ne 0) {
        throw ("aws {0} failed (exit {1}): {2}" -f ($args -join ' '), $LASTEXITCODE, (($out | Out-String).Trim()))
    }
    return ($out | Where-Object { $_ -isnot [System.Management.Automation.ErrorRecord] }) -join "`n"
}

function Get-QueueCount {
    param([string]$StatePath)
    try {
        $st = Get-Content -LiteralPath $StatePath -Raw | ConvertFrom-Json
        $n = @($st.pending.PSObject.Properties).Count
        if ($st.repairs) { $n += @($st.repairs.PSObject.Properties).Count }
        return $n
    } catch { return -1 }
}

function Get-Total {
    # The per-label lines read "wanted=3", the totals block reads "  wanted   9".
    param([string[]]$Lines, [string]$Name)
    $m = $Lines | Select-String -Pattern "^\s*$Name\s+(\d+)\s*$" | Select-Object -First 1
    if ($m) { [int]$m.Matches[0].Groups[1].Value } else { -1 }
}

function Import-Results {
    <#
        Pull a FINISHED run from s3://<bucket>/out/ into N:. Returns $null when there is
        none (no run.json = nothing finished). Order matters: album files first, then
        deletions, then state - so a failure part-way leaves out/ in place and the next
        run's recovery repeats it. Every step is idempotent.
    #>
    param([string]$Tag)
    $dir = Join-Path $env:TEMP "bcf-aws-$Tag"
    New-Item -ItemType Directory -Path $dir -Force | Out-Null
    $null = Invoke-Aws s3 cp --recursive --quiet "s3://$Bucket/out/" $dir --exclude 'media/*'
    if (-not (Test-Path -LiteralPath "$dir\run.json")) { return $null }
    $run = Get-Content -LiteralPath "$dir\run.json" -Raw | ConvertFrom-Json
    $changes = $null
    if (Test-Path -LiteralPath "$dir\changes.json") {
        $changes = Get-Content -LiteralPath "$dir\changes.json" -Raw -Encoding utf8 | ConvertFrom-Json
    }
    $files = @(); $deleted = @()
    if ($changes) { $files = @($changes.files); $deleted = @($changes.deleted) }

    if ($files.Count -gt 0) {
        # cp, not sync: sync lists the whole destination first, i.e. every file on the
        # media share. That took ~40 min a run, and exited 2 on 2026-12-31 after every
        # file had landed, so the renumbered tracks were never removed.
        $null = Invoke-Aws s3 cp --recursive --only-show-errors "s3://$Bucket/out/media/" $MediaDir
        $missing = @($files | Where-Object {
            -not (Test-Path -LiteralPath (Join-Path $MediaDir ($_ -replace '/', '\')))
        })
        if ($missing.Count -gt 0) {
            throw "pulled $($files.Count) file(s) but $($missing.Count) are not on N:, e.g. $($missing[0]); results left in S3"
        }
    }
    # Only renumbered tracks a repair replaced; their replacements were just verified.
    foreach ($rel in $deleted) {
        $p = Join-Path $MediaDir ($rel -replace '/', '\')
        if (Test-Path -LiteralPath $p) { Remove-Item -LiteralPath $p -Force }
    }
    if (Test-Path -LiteralPath "$dir\state.json") {
        Copy-Item -LiteralPath "$Root\state.json" -Destination "$Root\state.json.before-aws" -Force
        foreach ($f in @('state.json', 'state.status.json', 'token.json')) {
            if (Test-Path -LiteralPath "$dir\$f") {
                Copy-Item -LiteralPath "$dir\$f" -Destination "$Root\$f" -Force
            }
        }
    }
    return [pscustomobject]@{ Run = $run; Dir = $dir; Files = $files; Deleted = $deleted }
}

function Publish-Run {
    <#
        sweep.log lines and the dated report for one pulled run, in weekly-report.ps1's
        words. Returns 'blocked', 'failed', 'scanned' or 'drained'.
    #>
    param($Res, [string]$Stamp)
    $run = $Res.Run; $d = $Res.Dir
    $elapsed = [int]((([datetime]$run.finished) - ([datetime]$run.started)).TotalMinutes)
    $where = "on $($run.public_ip), commit $($run.commit)"
    $reportPath = ''
    $outcome = 'drained'

    if ($run.mode -eq 'scan') {
        if ($run.rc_scan -eq 75) {
            Copy-Item -LiteralPath "$d\scan.log" -Destination "$ReportDir\aws-$Stamp-BLOCKED.log" -Force -ErrorAction SilentlyContinue
            Write-Log "BLOCKED: Bandcamp served a bot check $where; scan stopped, no strikes counted. No success stamp; retries tomorrow."
            Write-Log "      log kept at $ReportDir\aws-$Stamp-BLOCKED.log"
            return 'blocked'
        }
        if ($run.rc_scan -ne 0) {
            Copy-Item -LiteralPath "$d\scan.log" -Destination "$ReportDir\aws-$Stamp-FAIL.log" -Force -ErrorAction SilentlyContinue
            $tail = (Get-Content -LiteralPath "$d\scan.log" -Tail 5 -ErrorAction SilentlyContinue) -join ' | '
            Write-Log "FAIL: scan exit $($run.rc_scan) $where after $elapsed min. $tail"
            return 'failed'
        }
        $outcome = 'scanned'
        $reportPath = Join-Path $ReportDir "$Stamp.txt"
        Get-Content -LiteralPath "$d\report.txt" -Encoding utf8 | Set-Content -LiteralPath $reportPath -Encoding utf8
        $body = Get-Content -LiteralPath $reportPath -Encoding utf8
        $wanted    = Get-Total $body 'wanted'
        $repairing = [Math]::Max((Get-Total $body 'repairing'), 0)
        $grown     = [Math]::Max((Get-Total $body 'grown'), 0)
        $held      = [Math]::Max((Get-Total $body 'held'), 0)
        $errors    = Get-Total $body 'error'
        $emails = ($body | Select-String -Pattern '\[needs email\]' -AllMatches).Count
        $labels = ($body | Select-String -Pattern '^=== .* ===$').Count - 1
        if ($wanted -eq 0 -and $repairing -eq 0 -and $grown -eq 0 -and $null -eq $run.rc_download) {
            if ($errors -eq 0) { Remove-Item -LiteralPath $reportPath -Force; $reportPath = '' }
            Write-Log ("done in {0} min {1}: nothing new across {2} labels, held={3}, errors={4}{5}" -f `
                $elapsed, $where, $labels, $held, $errors,
                $(if ($reportPath) { " -> $reportPath" } else { ' (no report written)' }))
        } else {
            Write-Log ("scan done {0}: WANTED={1} ({2} need email), REPAIRING={3}, GROWN={4}, held={5}, errors={6}, {7} labels -> {8}" -f `
                $where, $wanted, $emails, $repairing, $grown, $held, $errors, $labels, $reportPath)
            # Case-sensitive: Select-String ignores case by default, and the totals line
            # "  grown   0" then produced an ATTENTION line for nothing (first AWS run).
            if ($grown -gt 0) {
                $body | Select-String -CaseSensitive -Pattern '^\s*GROWN ' | ForEach-Object {
                    Write-Log ("  ATTENTION: " + $_.Line.Trim() + " - needs a manual --repair")
                }
            }
        }
    }

    if (Test-Path -LiteralPath "$d\guard.txt") {
        Get-Content -LiteralPath "$d\guard.txt" -Encoding utf8 |
            Where-Object { $_ -match '^guard:|^  \d' -and $_ -notmatch 'no collisions|queue is empty|dry run' } |
            ForEach-Object { Write-Log "  $_" }
    }

    if ($null -ne $run.rc_download) {
        if (-not $reportPath) { $reportPath = "$ReportDir\drain-$Stamp.txt" }
        Add-Content -LiteralPath $reportPath -Value "`n=== download ===" -Encoding utf8
        foreach ($stream in @("$d\download.out", "$d\download.log")) {
            if (Test-Path -LiteralPath $stream) {
                Get-Content -LiteralPath $stream -Encoding utf8 |
                    Where-Object { $_ -notmatch 'Downloading http.*: \d+%$' } |
                    Add-Content -LiteralPath $reportPath -Encoding utf8
            }
        }
        if (Test-Path -LiteralPath "$d\download.log") {
            Get-Content -LiteralPath "$d\download.log" -Encoding utf8 |
                Where-Object { $_ -match 'Auto-repaired "|Auto-repair of .* (refused|failed)' } |
                ForEach-Object { Write-Log ("  " + ($_ -replace '^.*?\[(INFO|WARNING|ERROR)\]\s*', '')) }
        }
        $q = $run.queued_before; $left = $run.queued_after
        $moved = "$($Res.Files.Count) file(s) to N:" + $(if ($Res.Deleted.Count) { ", $($Res.Deleted.Count) renumbered removed" } else { '' })
        if ($run.rc_download -eq 124) {
            Write-Log "FAIL: download timed out on AWS - killed. $left still queued; $moved."
        } elseif ($run.rc_download -eq 75) {
            Write-Log "BLOCKED: Bandcamp served a bot check during the download; no strikes counted, $left still queued; $moved."
            $script:DownloadBlocked = $true
        } elseif ($run.rc_download -ne 0) {
            $dtail = (Get-Content -LiteralPath "$d\download.log" -Tail 3 -ErrorAction SilentlyContinue) -join ' | '
            Write-Log "FAIL: download exit $($run.rc_download), $left still queued; $moved. $dtail"
        } else {
            Write-Log ("download done: {0} of {1} fetched, {2} still queued, {3} -> {4}" -f ($q - $left), $q, $left, $moved, $reportPath)
        }
    }
    if ($run.rc_collect -ne 0) {
        Write-Log "WARN: collecting the results on AWS failed (exit $($run.rc_collect)); see collect.txt in $d"
    }
    return $outcome
}

# --- Guard 1: NAS reachable ---------------------------------------------------
foreach ($p in @($Root, $MediaDir, "$Root\labels.yaml")) {
    if (-not (Test-Path -LiteralPath $p -ErrorAction SilentlyContinue)) {
        Write-Log "SKIP: '$p' not reachable - N: not mounted or NAS offline. Will retry tomorrow."
        exit 0
    }
}
if (-not (Test-Path -LiteralPath $ReportDir)) { New-Item -ItemType Directory -Path $ReportDir | Out-Null }
if (-not ($AwsProfile -and $Region -and $InstanceId -and $Bucket)) {
    Write-Log "FAIL: $settingsFile is missing or incomplete (profile, region, instance_id, bucket)."
    exit 1
}

# --- Guard 2: nothing else touching state.json ---------------------------------
# A local bandcampfree run, or another copy of this script. The lock outlives a crashed
# run by at most 6 h, longer than any run can take.
$running = Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='uv.exe'" |
    Where-Object { $_.CommandLine -like '*bandcampfree*' }
if ($running) {
    Write-Log "SKIP: bandcampfree already running locally (pid $($running.ProcessId -join ',')). Will retry tomorrow."
    exit 0
}
if (Test-Path -LiteralPath $LockFile) {
    $age = (Get-Date) - (Get-Item -LiteralPath $LockFile).LastWriteTime
    if ($age.TotalHours -lt 6) {
        Write-Log "SKIP: another AWS sweep holds $LockFile ($([int]$age.TotalMinutes) min old). Will retry tomorrow."
        exit 0
    }
}
Set-Content -LiteralPath $LockFile -Value "$PID $(Get-Date -Format o)"

$stamp = Get-Date -Format 'yyyy-MM-dd-HHmm'
$exit = 0
Get-ChildItem -LiteralPath $env:TEMP -Filter 'bcf-aws-*' -Directory -ErrorAction SilentlyContinue |
    Where-Object { $_.LastWriteTime -lt (Get-Date).AddDays(-7) } |
    Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
try {
  # do/while(false) so 'break' can end the run early and still reach finally + exit code.
  do {
    # --- Recover a finished run that was never pulled --------------------------
    $prev = Import-Results "recover-$stamp"
    if ($prev) {
        Write-Log "recovering a finished run from $($prev.Run.finished) whose results were never pulled"
        $o = Publish-Run $prev "$stamp-recovered"
        if ($o -eq 'scanned') { Set-Content -LiteralPath $StampFile -Value (Get-Date -Format 'o') }
        $null = Invoke-Aws s3 rm --recursive --quiet "s3://$Bucket/out/"
    }

    # --- Guard 3: due? Not due still drains a non-empty queue -------------------
    $mode = 'scan'
    if (-not $Force -and (Test-Path -LiteralPath $StampFile)) {
        $last = [datetime]::MinValue
        if ([datetime]::TryParse((Get-Content -LiteralPath $StampFile -Raw).Trim(), [ref]$last)) {
            $age = (Get-Date) - $last
            if ($age.TotalDays -lt $IntervalDays) {
                $queued = Get-QueueCount "$Root\state.json"
                if ($queued -le 0) {
                    Write-Log ("not due: last sweep {0:yyyy-MM-dd HH:mm} ({1:N1} days ago), {2} queued" -f $last, $age.TotalDays, [Math]::Max($queued, 0))
                    break
                }
                Write-Log ("not due: last sweep {0:yyyy-MM-dd HH:mm} ({1:N1} days ago), but {2} queued - draining" -f $last, $age.TotalDays, $queued)
                $mode = 'drain'
            }
        }
    }

    # --- Push the inputs ----------------------------------------------------------
    Write-Log ("sweep starting ({0})" -f $(if ($mode -eq 'scan') { 'scan all labels, then download' } else { 'drain only' }))
    $work = Join-Path $env:TEMP "bcf-aws-in-$stamp"
    New-Item -ItemType Directory -Path $work -Force | Out-Null
    $msw = [System.Diagnostics.Stopwatch]::StartNew()
    $mOut = & $Uv run --directory $Repo python -m bandcampsync.skeleton export "$Root\labels.yaml" $MediaDir "$work\manifest.json" 2>&1
    if ($LASTEXITCODE -ne 0) { throw "manifest export failed: $(($mOut | Out-String).Trim())" }
    Write-Log ("  manifest: {0} in {1:N0} s" -f (($mOut | Select-String 'exported').Line), $msw.Elapsed.TotalSeconds)
    foreach ($f in @('labels.yaml', 'state.json', 'token.json', 'client_secret.json', 'guard_pending_collisions.py')) {
        Copy-Item -LiteralPath "$Root\$f" -Destination "$work\$f"
    }
    $null = Invoke-Aws s3 sync --quiet --delete $work "s3://$Bucket/in/"

    # --- Run it -------------------------------------------------------------------
    try {
        $null = Invoke-Aws ec2 start-instances --instance-ids $InstanceId
        $null = Invoke-Aws ec2 wait instance-running --instance-ids $InstanceId
        $cmdFile = Join-Path $work 'command.json'
        $remote = "cd /opt/bandcampfree/repo && git fetch -q origin && git checkout -q -f -B sweep origin/$Branch && " +
                  "bash deploy/aws/sweep-remote.sh $Bucket $mode $MaxGb; rc=`$?; shutdown -h +3; exit `$rc"
        @{ commands = @($remote); executionTimeout = @("$($RunTimeoutMinutes * 60)") } |
            ConvertTo-Json -Compress | Set-Content -LiteralPath $cmdFile -Encoding ascii
        # The agent can take a minute after boot; a stale "Online" from the last run can
        # also make the first attempt fail. Retry rather than trusting the ping status.
        $commandId = $null
        for ($i = 0; $i -lt 12 -and -not $commandId; $i++) {
            try {
                $commandId = Invoke-Aws ssm send-command --instance-ids $InstanceId `
                    --document-name AWS-RunShellScript --parameters "file://$cmdFile" `
                    --comment "bandcampfree $mode $stamp" --query Command.CommandId --output text
            } catch { Start-Sleep -Seconds 15 }
        }
        if (-not $commandId) { throw "could not send the SSM command to $InstanceId" }

        $deadline = (Get-Date).AddMinutes($RunTimeoutMinutes + 10)
        $status = 'Pending'
        while ((Get-Date) -lt $deadline) {
            Start-Sleep -Seconds 30
            try {
                $status = Invoke-Aws ssm get-command-invocation --command-id $commandId `
                    --instance-id $InstanceId --query Status --output text
            } catch { continue }   # InvocationDoesNotExist for the first few seconds
            if ($status -in @('Success', 'Failed', 'TimedOut', 'Cancelled')) { break }
        }
        if ($status -ne 'Success') {
            $err = ''
            try {
                $err = Invoke-Aws ssm get-command-invocation --command-id $commandId `
                    --instance-id $InstanceId --query StandardOutputContent --output text
            } catch {}
            Write-Log ("  remote command {0}: {1}" -f $status, ((($err -split "`n") | Select-Object -Last 3) -join ' | '))
        }
    } finally {
        try { $null = Invoke-Aws ec2 stop-instances --instance-ids $InstanceId } catch {
            Write-Log "WARN: could not stop $InstanceId - it shuts itself down 3 min after the run. $_"
        }
    }

    # --- Pull and log ---------------------------------------------------------------
    $res = Import-Results $stamp
    if (-not $res) {
        Write-Log "FAIL: the AWS run left no results (command $status); nothing changed on N:, retries tomorrow."
        $exit = 1
        break
    }
    $outcome = Publish-Run $res $stamp
    $null = Invoke-Aws s3 rm --recursive --quiet "s3://$Bucket/out/"
    if ($outcome -eq 'scanned') { Set-Content -LiteralPath $StampFile -Value (Get-Date -Format 'o') }
    if ($outcome -eq 'blocked' -or $script:DownloadBlocked) { $exit = 75 }
    elseif ($outcome -eq 'failed') { $exit = 1 }

    Get-ChildItem -LiteralPath $ReportDir -Filter '*.txt' |
        Where-Object { $_.Name -ne 'sweep.log' } |
        Sort-Object LastWriteTime -Descending | Select-Object -Skip $KeepReports |
        Remove-Item -Force -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $work -Recurse -Force -ErrorAction SilentlyContinue
  } while ($false)
} catch {
    Write-Log "FAIL: $_"
    $exit = 1
} finally {
    Remove-Item -LiteralPath $LockFile -Force -ErrorAction SilentlyContinue
}
exit $exit
