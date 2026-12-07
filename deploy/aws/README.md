# Label sweep and collection sync on AWS

From 2026-11-30 Bandcamp's CDN answered the home IP with a "Client Challenge" bot check on
most mornings, while an AWS address got real JSON. The label sweep (`bandcampfree`) never
logs in, so it moved to AWS first (2026-12-04). The collection sync (`bandcampsync`) followed
on 2026-12-06 after six blocked mornings in seven; the home address never changes, so waiting
it out was not an option. That one logs in, so the account's cookies are now used from an AWS
address that differs every run - an accepted risk.

`nightly-aws.ps1` (scheduled, 05:30) runs `sync-aws.ps1` and then `sweep-aws.ps1`. They share
the instance and its lock, so they run in sequence rather than as two racing tasks.

**Home connects out; nothing connects in.** `sweep-aws.ps1` (home, scheduled) pushes inputs to
S3, starts the instance, sends `sweep-remote.sh` through SSM, waits, pulls the results onto
the NAS, stops the instance. The instance has no inbound ports and no SSH.

## Why a skeleton is enough

`bandcampfree` decides everything about the local collection from names: `LabelIndex` reads
directory names and `bandcamp_item_id.txt`, the growth check counts filenames, and
`extract_missing` (auto-repair) compares filenames with the archive. So AWS gets a
**manifest** of the label directories (`python -m bandcampsync.skeleton export`, ~3.5 min over
SMB, ~1.2 MB), rebuilds it with zero-byte placeholder tracks, and runs the unchanged code
against it. Afterwards `collect` stages what is new (downloads, tracks a repair added) and lists
what disappeared (renumbered tracks a repair replaced), and home applies exactly that.

Checked 2026-12-04 against the real NAS: for all 456 labels, `LabelIndex` over the skeleton
equals `LabelIndex` over `N:`, and growth counts match for the watch_growth labels.

### The collection sync's skeleton

`bandcampsync --dir-format zip` decides "already downloaded" from the ignore file, the names
of the media root's depth-1 and depth-2 directories, and the `bandcamp_item_id.txt` in them.
It also asks whether a band directory exists and whether a target directory is non-empty. So
`bandcampsync/collskeleton.py` exports exactly those two levels (~2 min, ~0.9 MB), the
instance rebuilds them with a zero-byte `.bcs-skeleton` in any directory that would otherwise
come out empty, and the unchanged sync runs against that. The ignore file travels on its own;
home merges back only the id lines the run added, so a hand edit made meanwhile survives.

Checked 2026-12-06 against the real NAS: `LocalMedia` over the skeleton gives the same ids,
names and ambiguous names as over `N:`, and every indexed directory answers "non-empty" the
same.

## Files

| file | where it runs | what it does |
|---|---|---|
| `nightly-aws.ps1` | home, scheduled | runs the two below in sequence |
| `sync-aws.ps1` | home | collection: guards, manifest, push, SSM, pull, ignore merge, `sync.log` |
| `sync-remote.sh` | instance, via SSM | skeleton, `bandcampsync`, collect, push |
| `sweep-aws.ps1` | home | labels: guards, manifest, push, SSM, pull, `sweep.log` |
| `sweep-remote.sh` | instance, via SSM | skeleton, `--report`, collision guard, `--pending-only`, collect, push |
| `provision.sh` | instance, once | git, uv, Python 3.13, repo clone, venv |
| `bandcampsync/skeleton.py` | both | label manifest: export / build / collect |
| `bandcampsync/collskeleton.py` | both | collection manifest: export / build / collect / merge-ignores |

Account-specific values (profile, region, instance id, bucket) are in
`N:\bandcampfree\aws-sweep.json`, **not in this public repo**.

## AWS resources (tag `Project=bandcampfree`)

- EC2 `bandcampfree-sweep`: Amazon Linux 2023, 50 GB gp3 (encrypted), IMDSv2, stopped except
  during a run. **t2.small, not t4g**: a new account's vCPU quota was 1 and every t4g has 2.
  It schedules its own shutdown 3 min after the remote script ends, so a home crash cannot
  leave it running. Its public IP changes every start.
- IAM role `bandcampfree-sweep`: `AmazonSSMManagedInstanceCore` + read/write on the bucket.
- Security group `bandcampfree-sweep`: no inbound rules.
- S3 bucket: `in/` (pushed by home each run), `out/` (results; lifecycle-expired after 7 days
  as a safety net, normally deleted by home right after the pull). The collection sync uses
  `sync/in/` and `sync/out/` the same way. `sync/in/cookies.txt` is deleted at the end of
  every run, success or not.

## Operating notes

- **`out/run.json` is the completion marker.** The remote script uploads it last; home only
  trusts an `out/` that has it. A finished run that was never pulled is recovered at the start
  of the next run, before anything new is pushed, and the remote script refuses to start while
  one is waiting (exit 4).
- **The collection pull never overwrites.** New files arrive in `N:\_bcs_temp\aws-<stamp>\` and
  are moved into place only where nothing exists; a clash (N: is case-insensitive, ext4 is
  not, so a "new" path can name an existing album) is left there and logged as `WARN`.
- **Case is the one known difference.** Where a band directory exists on N: in another case
  than Bandcamp's band name, the remote sync may file a new album at the root, not under it.
- **Stale cookies** fail the run on AWS the same way they did at home: `sync.log` says
  `looks like stale cookies`, and the fix is still re-exporting to the same file at home.
- **Do not run `bandcampfree` locally while an AWS sweep is in flight.** The pull replaces
  `state.json` with the AWS copy, discarding whatever a local run wrote meanwhile. The driver
  holds `N:\bandcampfree\aws-sweep.lock` for the duration and keeps the previous state as
  `state.json.before-aws`.
- **Test a branch** with `-Branch <name>`; the instance checks out `origin/<branch>`, so it must
  be pushed. `-AwsProfile personal` uses the SSO login instead of the scheduled profile.
- **Names Linux cannot hold**: ext4 caps a filename at 255 bytes, NTFS at 255 UTF-16 units, so a
  long CJK track name can fail on AWS. A placeholder that cannot be built is listed in
  `skeleton.txt`; a download that cannot be extracted fails like any other album (strikes).
- **Names Windows refuses** (`: ? * " < > |`) are translated with zipfile's own Windows rule
  before upload, matching what an extraction at home would have produced.
