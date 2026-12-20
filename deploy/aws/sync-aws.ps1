# bandcampsync collection sync, run on AWS and driven entirely from home.
#
# Why: from 2026-11-30 Bandcamp's bot check blocked the home IP on six mornings in seven,
# and the home address never changes. The label sweep moved to AWS on 2026-12-04
# (sweep-aws.ps1); this moves the collection sync too (Erik, 2026-12-06), accepting that
# the account's cookies are now used from an AWS address that changes every run.
#
# Every connection goes OUT from this machine, as for the sweep. One run:
#
#   1. export a manifest of the media root's two directory levels (collskeleton.py)
#   2. push it, the cookies and the ignore file to s3://<bucket>/sync/in/
#   3. start the instance, send deploy/aws/sync-remote.sh through SSM, wait, stop it
#   4. pull s3://<bucket>/sync/out/: new files onto N: (never overwriting), then the ids
#      the run added merged into the home ignore file
#      and publish the run's growth check (bandcampsync/growth.py) to growth.status.json
#   5. log to logs\sync.log in weekly-sync.ps1's words, tagged [aws]
#
# The cookies are deleted from S3 at the end of every run and from the instance before
# it uploads anything. weekly-sync.ps1 stays on N: as the local fallback.

[CmdletBinding()]
param(
    [double]$IntervalDays = 0.8,
    [int]$KeepLogs = 30,
    [switch]$Force,
    # Report only - no downloads, no stamp. For testing the plumbing.
    [switch]$ReportOnly,
    [string]$Branch = 'main',
    # The remote sync's own limit is 240 min (weekly-sync.ps1's); plus setup.
    [int]$RunTimeoutMinutes = 260,
    [string]$Root = 'N:\bandcampsync',
    [string]$MediaDir = 'N:\Bandcamp (FLAC)',
    [string]$Cookies = 'C:\projects\bandcampsync\bandcamp.com_cookies (1).txt',
    # Shared with sweep-aws.ps1: settings and the one-run-at-a-time instance lock.
    [string]$SweepRoot = 'N:\bandcampfree',
    [string]$AwsProfile = '',
    [string]$Region = '',
    [string]$InstanceId = '',
    [string]$Bucket = ''
)

$ErrorActionPreference = 'Stop'

$settingsFile = "$SweepRoot\aws-sweep.json"
if (Test-Path -LiteralPath $settingsFile -ErrorAction SilentlyContinue) {
    $settings = Get-Content -LiteralPath $settingsFile -Raw | ConvertFrom-Json
    if (-not $AwsProfile) { $AwsProfile = $settings.profile }
    if (-not $Region)     { $Region     = $settings.region }
    if (-not $InstanceId) { $InstanceId = $settings.instance_id }
    if (-not $Bucket)     { $Bucket     = $settings.bucket }
}

$Repo       = 'C:\projects\bandcampsync'
$Uv         = 'C:\Program Files\uv\bin\uv.exe'
$LogDir     = "$Root\logs"
$StampFile  = "$LogDir\.last-success"
$LogFile    = "$LogDir\sync.log"
$IgnoreFile = "$MediaDir\.bandcamp-ignore"
$LockFile   = "$SweepRoot\aws-sweep.lock"
$StageRoot  = 'N:\_bcs_temp'

$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'

function Write-Log {
    param([string]$Message)
    $line = "{0}  [aws] {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Message
    Write-Host $line
    try { Add-Content -LiteralPath $LogFile -Value $line -ErrorAction Stop } catch {}
}

function Invoke-Aws {
    $ErrorActionPreference = 'Continue'
    $out = & aws @args --profile $AwsProfile --region $Region 2>&1
    if ($LASTEXITCODE -ne 0) {
        throw ("aws {0} failed (exit {1}): {2}" -f ($args -join ' '), $LASTEXITCODE, (($out | Out-String).Trim()))
    }
    return ($out | Where-Object { $_ -isnot [System.Management.Automation.ErrorRecord] }) -join "`n"
}

function Import-Results {
    <#
        Pull a FINISHED run from sync/out/. $null when there is none. Files first, then the
        ignore merge, so a failure part-way leaves sync/out/ for the next run's recovery;
        both steps are idempotent (a file already moved is recognised, an id already
        merged is skipped).
    #>
    param([string]$Tag)
    $dir = Join-Path $env:TEMP "bcs-aws-$Tag"
    New-Item -ItemType Directory -Path $dir -Force | Out-Null
    $null = Invoke-Aws s3 cp --recursive --quiet "s3://$Bucket/sync/out/" $dir --exclude 'media/*'
    if (-not (Test-Path -LiteralPath "$dir\run.json")) { return $null }
    $run = Get-Content -LiteralPath "$dir\run.json" -Raw | ConvertFrom-Json
    $files = @()
    if (Test-Path -LiteralPath "$dir\changes.json") {
        $files = @((Get-Content -LiteralPath "$dir\changes.json" -Raw -Encoding utf8 | ConvertFrom-Json).files)
    }

    $conflicts = @()
    if ($files.Count -gt 0) {
        # Through a staging dir on the same share, so nothing on N: is ever overwritten:
        # aws s3 sync would replace a file that differs, and N: is case-insensitive where
        # the instance is not, so a "new" path can name an existing album.
        $stage = "$StageRoot\aws-$Tag"
        $null = Invoke-Aws s3 sync --quiet "s3://$Bucket/sync/out/media/" $stage
        foreach ($rel in $files) {
            $src = Join-Path $stage ($rel -replace '/', '\')
            $dst = Join-Path $MediaDir ($rel -replace '/', '\')
            if (Test-Path -LiteralPath $dst) {
                if ((Test-Path -LiteralPath $src) -and (Get-Item -LiteralPath $src).Length -ne (Get-Item -LiteralPath $dst).Length) {
                    $conflicts += $rel
                    continue
                }
                if (Test-Path -LiteralPath $src) { Remove-Item -LiteralPath $src -Force }
                continue
            }
            if (-not (Test-Path -LiteralPath $src)) { throw "staged file missing: $rel; results left in S3" }
            New-Item -ItemType Directory -Path (Split-Path $dst) -Force | Out-Null
            Move-Item -LiteralPath $src -Destination $dst
        }
        if ($conflicts.Count -eq 0) {
            Remove-Item -LiteralPath $stage -Recurse -Force -ErrorAction SilentlyContinue
        }
    }

    $added = @()
    if (Test-Path -LiteralPath "$dir\bandcamp-ignore") {
        $pushed = "$dir\pushed-ignore"
        $null = Invoke-Aws s3 cp --quiet "s3://$Bucket/sync/in/bandcamp-ignore" $pushed
        Copy-Item -LiteralPath $IgnoreFile -Destination "$IgnoreFile.before-aws" -Force
        $m = & $Uv run --directory $Repo python -m bandcampsync.collskeleton merge-ignores $IgnoreFile $pushed "$dir\bandcamp-ignore" 2>&1
        if ($LASTEXITCODE -ne 0) { throw "ignore-file merge failed: $(($m | Out-String).Trim())" }
        $added = @(($m | Select-String 'merged (\d+)').Matches | ForEach-Object { $_.Groups[1].Value })
    }
    return [pscustomobject]@{ Run = $run; Dir = $dir; Files = $files; Conflicts = $conflicts; Stage = "$StageRoot\aws-$Tag" }
}

function Publish-Run {
    <# sync.log lines for one pulled run, in weekly-sync.ps1's words. Returns the exit code. #>
    param($Res, [string]$Stamp)
    $run = $Res.Run; $d = $Res.Dir
    $mins = [int]((([datetime]$run.finished) - ([datetime]$run.started)).TotalMinutes)
    $where = "on $($run.public_ip), commit $($run.commit)"
    $body = if (Test-Path -LiteralPath "$d\sync.log") { Get-Content -LiteralPath "$d\sync.log" -Encoding utf8 } else { @() }
    $rc = 0

    if ($Res.Conflicts.Count -gt 0) {
        Write-Log ("WARN: {0} file(s) would have overwritten something on N: and were left in {1}, e.g. {2}" -f `
            $Res.Conflicts.Count, $Res.Stage, $Res.Conflicts[0])
    }
    if ($run.rc_collect -ne 0) {
        Write-Log "WARN: collecting the results on AWS failed (exit $($run.rc_collect)); see collect.txt in $d"
    }

    if ($run.rc_sync -eq 75) {
        Copy-Item -LiteralPath "$d\sync.log" -Destination "$LogDir\$Stamp-BLOCKED.txt" -Force -ErrorAction SilentlyContinue
        Write-Log "BLOCKED: Bandcamp served a bot check $where after $mins min - NOT a cookie problem. No success stamp; retries tomorrow."
        Write-Log "      full log kept at $LogDir\$Stamp-BLOCKED.txt"
        return 75
    }
    if ($run.rc_sync -eq 124) {
        Copy-Item -LiteralPath "$d\sync.log" -Destination "$LogDir\$Stamp-TIMEOUT.txt" -Force -ErrorAction SilentlyContinue
        Write-Log "FAIL: timed out on AWS after 240 min - killed. $($Res.Files.Count) file(s) to N:. No success stamp; retries tomorrow."
        return 1
    }
    if ($run.rc_sync -ne 0) {
        $tail = ($body | Select-Object -Last 5) -join ' | '
        Write-Log "FAIL: exit $($run.rc_sync) $where after $mins min. $tail"
        if ($tail -match 'cookies|identity|authenticat') {
            Write-Log "      looks like stale cookies - re-export to '$Cookies'"
        }
        Copy-Item -LiteralPath "$d\sync.log" -Destination "$LogDir\$Stamp-FAIL.txt" -Force -ErrorAction SilentlyContinue
        Write-Log "      full log kept at $LogDir\$Stamp-FAIL.txt"
        return $run.rc_sync
    }

    if ($run.mode -eq 'report') {
        $out = Get-Content -LiteralPath "$d\sync.out" -Encoding utf8 -ErrorAction SilentlyContinue
        $missing = ($out | Select-String -Pattern '^\s*Missing:\s+(\d+)\s*$' | Select-Object -First 1)
        $count = if ($missing) { [int]$missing.Matches[0].Groups[1].Value } else { -1 }
        $logPath = "$LogDir\$Stamp-report.txt"
        $out | Set-Content -LiteralPath $logPath -Encoding utf8
        Write-Log ("report done in {0} min {1}: {2} missing item(s) -> {3}" -f $mins, $where, $count, $logPath)
        return 0
    }

    # Same parsing as weekly-sync.ps1: "will download" counts attempts; an attempt failed
    # if an [ERROR] line names it.
    $attempted = @($body | Select-String -Pattern 'New media item, will download: "(.+?)" \(id:(\d+)\)')
    $errors    = @($body | Select-String -Pattern '\[ERROR\]')
    $expired   = @($body | Select-String -Pattern 'requires email confirmation')
    if ($attempted.Count -gt 0 -or $errors.Count -gt 0) {
        $logPath = "$LogDir\$Stamp.txt"
        $body | Set-Content -LiteralPath $logPath -Encoding utf8
        $errorText = ($errors | ForEach-Object { $_.Line }) -join "`n"
        $landed = @(); $failed = @()
        foreach ($m in $attempted) {
            $name = $m.Matches[0].Groups[1].Value
            if ($errorText.Contains($name)) { $failed += $name } else { $landed += $name }
        }
        Write-Log ("done in {0} min {1}: {2} new item(s), {3} failed, errors={4}, {5} file(s) to N: -> {6}" -f `
            $mins, $where, $landed.Count, $failed.Count, $errors.Count, $Res.Files.Count, $logPath)
        foreach ($name in $landed) { Write-Log ("      + {0}" -f $name) }
        foreach ($name in $failed) { Write-Log ("      x {0}" -f $name) }
        if ($expired.Count -gt 0) {
            Write-Log ("      {0} item(s) need email confirmation on Bandcamp - claim them by hand" -f $expired.Count)
        }
    } else {
        Write-Log ("done in {0} min {1}: nothing new (no log written)" -f $mins, $where)
    }

    # Purchases that gained tracks since download, for the morning report. Never fails the
    # run: the sync itself has already succeeded.
    if (Test-Path -LiteralPath "$d\growth.json") {
        $g = & $Uv run --directory $Repo python -m bandcampsync.growth publish "$d\growth.json" "$Root\growth.status.json" "$Root\growth-holds.json" 2>&1
        if ($LASTEXITCODE -eq 0) { Write-Log ("      {0}" -f ($g | Select-String '^growth:').Line) }
        else { Write-Log "WARN: growth check could not be published: $(($g | Out-String).Trim())" }
    } else {
        Write-Log "WARN: the run left no growth check; see $d\sync.log"
    }
    Set-Content -LiteralPath $StampFile -Value (Get-Date -Format 'o')
    return 0
}

# --- Guard 1: everything there ------------------------------------------------
foreach ($p in @($Root, $MediaDir, $IgnoreFile, $Cookies, $SweepRoot)) {
    if (-not (Test-Path -LiteralPath $p -ErrorAction SilentlyContinue)) {
        Write-Log "SKIP: '$p' not reachable - N: not mounted, NAS offline, or cookies file moved. Will retry tomorrow."
        exit 0
    }
}
foreach ($dd in @($LogDir, $StageRoot)) {
    if (-not (Test-Path -LiteralPath $dd)) { New-Item -ItemType Directory -Path $dd | Out-Null }
}
if (-not ($AwsProfile -and $Region -and $InstanceId -and $Bucket)) {
    Write-Log "FAIL: $settingsFile is missing or incomplete (profile, region, instance_id, bucket)."
    exit 1
}

# --- Guard 2: due? ---------------------------------------------------------------
# Before the lock: a not-due day must not touch S3 or the instance. A finished run left
# unpulled is still recovered on the next due day, before anything new is pushed.
if (-not $Force -and -not $ReportOnly -and (Test-Path -LiteralPath $StampFile)) {
    $last = [datetime]::MinValue
    if ([datetime]::TryParse((Get-Content -LiteralPath $StampFile -Raw).Trim(), [ref]$last)) {
        $age = (Get-Date) - $last
        if ($age.TotalDays -lt $IntervalDays) {
            Write-Log ("not due: last sync {0:yyyy-MM-dd HH:mm} ({1:N1} days ago)" -f $last, $age.TotalDays)
            exit 0
        }
    }
}

# --- Guard 3: one bandcamp job at a time -------------------------------------------
$running = Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='uv.exe'" |
    Where-Object { $_.CommandLine -like '*bandcampsync*' -or $_.CommandLine -like '*bandcampfree*' }
if ($running) {
    Write-Log "SKIP: another bandcamp job already running locally (pid $($running.ProcessId -join ',')). Will retry tomorrow."
    exit 0
}
if (Test-Path -LiteralPath $LockFile) {
    $age = (Get-Date) - (Get-Item -LiteralPath $LockFile).LastWriteTime
    if ($age.TotalHours -lt 6) {
        Write-Log "SKIP: another AWS run holds $LockFile ($([int]$age.TotalMinutes) min old). Will retry tomorrow."
        exit 0
    }
}
Set-Content -LiteralPath $LockFile -Value "$PID sync $(Get-Date -Format o)"

$stamp = Get-Date -Format 'yyyy-MM-dd-HHmm'
$exit = 0
Get-ChildItem -LiteralPath $env:TEMP -Filter 'bcs-aws-*' -Directory -ErrorAction SilentlyContinue |
    Where-Object { $_.LastWriteTime -lt (Get-Date).AddDays(-7) } |
    Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
try {
  do {
    # --- Recover a finished run that was never pulled ------------------------------
    $prev = Import-Results "recover-$stamp"
    if ($prev) {
        Write-Log "recovering a finished run from $($prev.Run.finished) whose results were never pulled"
        $null = Publish-Run $prev "aws-$stamp-recovered"
        $null = Invoke-Aws s3 rm --recursive --quiet "s3://$Bucket/sync/out/"
    }

    # --- Push the inputs --------------------------------------------------------------
    $mode = if ($ReportOnly) { 'report' } else { 'sync' }
    Write-Log ("sync starting ({0})" -f $(if ($ReportOnly) { 'report only' } else { 'download, flac, -j 3' }))
    $work = Join-Path $env:TEMP "bcs-aws-in-$stamp"
    New-Item -ItemType Directory -Path $work -Force | Out-Null
    $msw = [System.Diagnostics.Stopwatch]::StartNew()
    $mOut = & $Uv run --directory $Repo python -m bandcampsync.collskeleton export $MediaDir "$work\manifest.json" 2>&1
    if ($LASTEXITCODE -ne 0) { throw "manifest export failed: $(($mOut | Out-String).Trim())" }
    Write-Log ("  manifest: {0} in {1:N0} s" -f (($mOut | Select-String 'exported').Line), $msw.Elapsed.TotalSeconds)
    Copy-Item -LiteralPath $Cookies -Destination "$work\cookies.txt"
    Copy-Item -LiteralPath $IgnoreFile -Destination "$work\bandcamp-ignore"
    try {
        $null = Invoke-Aws s3 sync --quiet --delete $work "s3://$Bucket/sync/in/"
    } finally {
        Remove-Item -LiteralPath "$work\cookies.txt" -Force -ErrorAction SilentlyContinue
    }

    # --- Run it -----------------------------------------------------------------------
    try {
        $null = Invoke-Aws ec2 start-instances --instance-ids $InstanceId
        $null = Invoke-Aws ec2 wait instance-running --instance-ids $InstanceId
        $cmdFile = Join-Path $work 'command.json'
        $remote = "cd /opt/bandcampfree/repo && git fetch -q origin && git checkout -q -f -B sweep origin/$Branch && " +
                  "bash deploy/aws/sync-remote.sh $Bucket $mode; rc=`$?; shutdown -h +3; exit `$rc"
        @{ commands = @($remote); executionTimeout = @("$($RunTimeoutMinutes * 60)") } |
            ConvertTo-Json -Compress | Set-Content -LiteralPath $cmdFile -Encoding ascii
        $commandId = $null
        for ($i = 0; $i -lt 12 -and -not $commandId; $i++) {
            try {
                $commandId = Invoke-Aws ssm send-command --instance-ids $InstanceId `
                    --document-name AWS-RunShellScript --parameters "file://$cmdFile" `
                    --comment "bandcampsync $mode $stamp" --query Command.CommandId --output text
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
            } catch { continue }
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
        try {
            $null = Invoke-Aws ec2 stop-instances --instance-ids $InstanceId
            # The sweep may start it again straight after; it cannot while it is stopping.
            $null = Invoke-Aws ec2 wait instance-stopped --instance-ids $InstanceId
        } catch {
            Write-Log "WARN: could not stop $InstanceId - it shuts itself down 3 min after the run. $_"
        }
    }

    # --- Pull and log -----------------------------------------------------------------
    $res = Import-Results $stamp
    if (-not $res) {
        Write-Log "FAIL: the AWS run left no results (command $status); nothing changed on N:, retries tomorrow."
        $exit = 1
        break
    }
    $exit = Publish-Run $res $stamp
    $null = Invoke-Aws s3 rm --recursive --quiet "s3://$Bucket/sync/out/"

    Get-ChildItem -LiteralPath $LogDir -Filter '*.txt' |
        Where-Object { $_.Name -ne 'sync.log' } |
        Sort-Object LastWriteTime -Descending | Select-Object -Skip $KeepLogs |
        Remove-Item -Force -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $work -Recurse -Force -ErrorAction SilentlyContinue
  } while ($false)
} catch {
    Write-Log "FAIL: $_"
    $exit = 1
} finally {
    # The cookies never stay in S3 between runs.
    try { $null = Invoke-Aws s3 rm --quiet "s3://$Bucket/sync/in/cookies.txt" } catch {
        Write-Log "WARN: could not delete the cookies from S3: $_"
    }
    Remove-Item -LiteralPath $LockFile -Force -ErrorAction SilentlyContinue
}
exit $exit
