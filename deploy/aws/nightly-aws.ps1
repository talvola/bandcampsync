# The nightly Bandcamp run on AWS: collection sync, then label sweep, one after the other.
#
# Both use the same instance and the same lock, so one scheduled task runs them in
# sequence rather than two tasks racing for it. Short job first, as at home (05:30 sync,
# 06:00 sweep). Each script keeps its own due check, guards, log and exit code, and runs
# in its own pwsh so an `exit` in one cannot end the other. The sweep runs even when the
# sync fails or is blocked: they share nothing but the instance.
#
# Exit code: the sync's if it failed, else the sweep's.

[CmdletBinding()]
param(
    [switch]$Force
)

$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$extra = @(); if ($Force) { $extra += '-Force' }

& pwsh -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "$here\sync-aws.ps1" @extra
$syncRc = $LASTEXITCODE
& pwsh -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "$here\sweep-aws.ps1" @extra
$sweepRc = $LASTEXITCODE

exit $(if ($syncRc -ne 0) { $syncRc } else { $sweepRc })
