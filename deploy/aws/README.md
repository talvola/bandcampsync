# Label sweep on AWS

From 2026-11-30 Bandcamp's CDN answered the home IP with a "Client Challenge" bot check on
most mornings, while an AWS address got real JSON. The label sweep (`bandcampfree`) never
logs in, so it moved to AWS. The collection sync uses account cookies and stays home.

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

## Files

| file | where it runs | what it does |
|---|---|---|
| `sweep-aws.ps1` | home, scheduled | guards, manifest, push, SSM, pull, `sweep.log` |
| `sweep-remote.sh` | instance, via SSM | skeleton, `--report`, collision guard, `--pending-only`, collect, push |
| `provision.sh` | instance, once | git, uv, Python 3.13, repo clone, venv |
| `bandcampsync/skeleton.py` | both | export / build / collect |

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
  as a safety net, normally deleted by home right after the pull).

## Operating notes

- **`out/run.json` is the completion marker.** The remote script uploads it last; home only
  trusts an `out/` that has it. A finished run that was never pulled is recovered at the start
  of the next run, before anything new is pushed, and the remote script refuses to start while
  one is waiting (exit 4).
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
