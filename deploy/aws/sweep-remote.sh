#!/bin/bash
# The AWS half of the label sweep. Run by sweep-aws.ps1 through SSM, never by hand.
#
#   sweep-remote.sh <bucket> <scan|drain> <max_gb>
#
# Pulls s3://<bucket>/in/ (labels.yaml, state.json, Gmail token + secret, the collision
# guard, and the media manifest exported at home), rebuilds the label directories as a
# skeleton (bandcampsync/skeleton.py explains why that is enough), runs the same two
# bandcampfree legs as weekly-report.ps1, and pushes everything back to s3://<bucket>/out/.
# It interprets nothing: the home script reads the exit codes and logs and writes
# sweep.log, exactly as it did when the sweep ran locally.
#
# out/run.json is uploaded LAST. Its presence is what tells home the run finished and the
# results are complete; anything in out/ without it is a crashed run and is ignored.
set -u

BUCKET=$1
MODE=$2
MAX_GB=${3:-15}

BASE=/opt/bandcampfree
REPO=$BASE/repo
W=$BASE/run
export UV_PYTHON_INSTALL_DIR=$BASE/python
export PYTHONUTF8=1
export PATH=/usr/local/bin:$PATH

started=$(date -u +%FT%TZ)
rm -rf "$W"
mkdir -p "$W/in" "$W/media" "$W/tmp" "$W/out/media"
# A finished run's results that home has not pulled yet would be destroyed by the next
# run, with the state that records them. Home pulls them first; refuse rather than guess.
if aws s3 ls "s3://$BUCKET/out/run.json" > /dev/null 2>&1; then
    echo "REFUSED: s3://$BUCKET/out/ holds a finished run home has not pulled yet"
    exit 4
fi
# Anything else in out/ is a crashed run's leftovers, never complete: clear it.
aws s3 rm --recursive --quiet "s3://$BUCKET/out/"
aws s3 cp --recursive --quiet "s3://$BUCKET/in/" "$W/in/" || { echo "could not fetch in/"; exit 2; }

cd "$REPO" || exit 2
uv sync -q --extra gmail || { echo "uv sync failed"; exit 2; }

# The guard reads media_dir from the config itself rather than taking -d, so point the
# copy at the skeleton. Checked, because a silent miss would guard against N: (nothing).
sed -i "s|^  media_dir: .*|  media_dir: \"$W/media\"|" "$W/in/labels.yaml"
grep -q "^  media_dir: \"$W/media\"" "$W/in/labels.yaml" || { echo "media_dir rewrite failed"; exit 2; }

uv run python -m bandcampsync.skeleton build "$W/in/manifest.json" "$W/media" > "$W/out/skeleton.txt" 2>&1 \
    || { echo "skeleton build failed"; cat "$W/out/skeleton.txt"; exit 2; }

BCF=(uv run python bin/bandcampfree
     -C "$W/in/labels.yaml" -s "$W/in/state.json" -d "$W/media"
     --client-secret "$W/in/client_secret.json" --token "$W/in/token.json"
     -t "$W/tmp")

pending_count() {
    uv run python -c "import json,sys; s=json.load(open(sys.argv[1], encoding='utf-8')); print(len(s.get('pending') or {}) + len(s.get('repairs') or {}))" "$W/in/state.json" 2>/dev/null || echo -1
}

rc_scan=null
rc_dl=null
queued_before=null
queued_after=null

if [ "$MODE" = scan ]; then
    timeout 90m "${BCF[@]}" --report > "$W/out/report.txt" 2> "$W/out/scan.log"
    rc_scan=$?
fi

if [ "$MODE" = drain ] || [ "$rc_scan" = 0 ]; then
    uv run python "$W/in/guard_pending_collisions.py" "$W/in/state.json" "$W/in/labels.yaml" --apply \
        > "$W/out/guard.txt" 2>&1
    queued_before=$(pending_count)
    if [ "$queued_before" -gt 0 ] 2>/dev/null; then
        timeout 120m "${BCF[@]}" --pending-only --max-gb "$MAX_GB" > "$W/out/download.out" 2> "$W/out/download.log"
        rc_dl=$?
        queued_after=$(pending_count)
    fi
fi

uv run python -m bandcampsync.skeleton collect "$W/in/manifest.json" "$W/media" "$W/out/media" "$W/out/changes.json" \
    > "$W/out/collect.txt" 2>&1
rc_collect=$?

for f in state.json state.status.json token.json; do
    [ -f "$W/in/$f" ] && cp "$W/in/$f" "$W/out/$f"
done

ip=$(curl -s --max-time 5 https://checkip.amazonaws.com || true)
cat > "$W/out/run.json" <<EOF
{"mode": "$MODE", "started": "$started", "finished": "$(date -u +%FT%TZ)",
 "rc_scan": $rc_scan, "rc_download": $rc_dl, "rc_collect": $rc_collect,
 "queued_before": $queued_before, "queued_after": $queued_after,
 "public_ip": "$ip", "commit": "$(git rev-parse --short HEAD)"}
EOF

aws s3 sync --quiet --exclude run.json "$W/out/" "s3://$BUCKET/out/" || { echo "upload failed"; exit 3; }
aws s3 cp --quiet "$W/out/run.json" "s3://$BUCKET/out/run.json" || { echo "upload failed"; exit 3; }
cat "$W/out/run.json"
