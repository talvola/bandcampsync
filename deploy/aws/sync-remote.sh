#!/bin/bash
# The AWS half of the collection sync. Run by sync-aws.ps1 through SSM, never by hand.
#
#   sync-remote.sh <bucket> <sync|report>
#
# Pulls s3://<bucket>/sync/in/ (cookies.txt, bandcamp-ignore, manifest.json exported at
# home), rebuilds the media root's two directory levels as a skeleton
# (bandcampsync/collskeleton.py explains why that is enough), runs bandcampsync exactly as
# weekly-sync.ps1 does, and pushes the new files, the updated ignore file and the logs to
# s3://<bucket>/sync/out/. Home interprets everything and writes sync.log.
#
# sync/out/run.json is uploaded LAST: its presence is what says the results are complete.
# The cookies are deleted from this machine before anything is uploaded.
set -u

BUCKET=$1
MODE=$2
IN=s3://$BUCKET/sync/in
OUT=s3://$BUCKET/sync/out

BASE=/opt/bandcampfree
REPO=$BASE/repo
W=$BASE/sync-run
export UV_PYTHON_INSTALL_DIR=$BASE/python
export PYTHONUTF8=1
export PATH=/usr/local/bin:$PATH

started=$(date -u +%FT%TZ)
rm -rf "$W"
mkdir -p "$W/in" "$W/media" "$W/tmp" "$W/out/media"
trap 'rm -f "$W/in/cookies.txt"' EXIT

# A finished run home has not pulled holds the only record of what it downloaded (the
# ignore file). Home pulls it first; refuse rather than destroy it.
if aws s3 ls "$OUT/run.json" > /dev/null 2>&1; then
    echo "REFUSED: $OUT/ holds a finished run home has not pulled yet"
    exit 4
fi
aws s3 rm --recursive --quiet "$OUT/"
aws s3 cp --recursive --quiet "$IN/" "$W/in/" || { echo "could not fetch sync/in/"; exit 2; }
for f in cookies.txt bandcamp-ignore manifest.json; do
    [ -s "$W/in/$f" ] || { echo "sync/in/$f missing"; exit 2; }
done

cd "$REPO" || exit 2
uv sync -q --extra gmail || { echo "uv sync failed"; exit 2; }

uv run python -m bandcampsync.collskeleton build "$W/in/manifest.json" "$W/media" > "$W/out/skeleton.txt" 2>&1 \
    || { echo "skeleton build failed"; cat "$W/out/skeleton.txt"; exit 2; }

BCS=(uv run python bin/bandcampsync -c "$W/in/cookies.txt" -d "$W/media"
     -I "$W/in/bandcamp-ignore" --dir-format zip -t "$W/tmp")
if [ "$MODE" = report ]; then
    BCS+=(--report)
else
    BCS+=(-f flac -j 3 --growth-file "$W/out/growth.json" --track-counts "$W/in/manifest.json")
fi
# weekly-sync.ps1's TimeoutMinutes. stderr is the run log; stdout carries the report table.
timeout 240m "${BCS[@]}" > "$W/out/sync.out" 2> "$W/out/sync.log"
rc_sync=$?
rm -f "$W/in/cookies.txt"

uv run python -m bandcampsync.collskeleton collect "$W/in/manifest.json" "$W/media" "$W/out/media" "$W/out/changes.json" \
    > "$W/out/collect.txt" 2>&1
rc_collect=$?
cp "$W/in/bandcamp-ignore" "$W/out/bandcamp-ignore"

ip=$(curl -s --max-time 5 https://checkip.amazonaws.com || true)
cat > "$W/out/run.json" <<EOF
{"mode": "$MODE", "started": "$started", "finished": "$(date -u +%FT%TZ)",
 "rc_sync": $rc_sync, "rc_collect": $rc_collect,
 "public_ip": "$ip", "commit": "$(git rev-parse --short HEAD)"}
EOF

aws s3 sync --quiet --exclude run.json "$W/out/" "$OUT/" || { echo "upload failed"; exit 3; }
aws s3 cp --quiet "$W/out/run.json" "$OUT/run.json" || { echo "upload failed"; exit 3; }
cat "$W/out/run.json"
