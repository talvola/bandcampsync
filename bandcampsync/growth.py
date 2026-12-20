"""Nightly check for purchases that gained tracks after they were downloaded.

Dedup asks only whether an album is already here, and its item_id does not change when the
artist adds tracks, so the first download is final. Kekal's "Kanata" says as much on its
page: a work in progress, more songs to come. report.check_growth finds such albums; this
module runs it at the end of every sync and keeps the result where the morning report
reads it. It reports only - nothing is downloaded.

  write_candidates  (wherever the sync runs)  every purchase short of tracks, as JSON. On
                    AWS the tree is a skeleton without audio files, so the counts come
                    from the manifest (collskeleton.track_counts).
  publish           (home)  candidates minus held ones -> the status file
  hold              (home)  park a false positive until its track count changes

Holds live in their own file because only home writes them and the status file is
replaced by every run.
"""

import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path

from .logger import get_logger
from .report import check_growth, growth_results

log = get_logger("growth")


def write_candidates(
    purchases, local_media, ignores, dir_format, out_path, counts=None
):
    """Write every purchase holding fewer tracks than bandcamp lists.

    counts maps a directory's POSIX path under the media root to its number of audio
    files; without it the files are counted on disk.
    """
    count = None
    if counts is not None:

        def count(path):
            return counts.get(path.relative_to(local_media.media_dir).as_posix())

    results = growth_results(purchases, ignores)
    grown, unresolved = check_growth(results, local_media, dir_format, count=count)
    data = {
        "checked": len(results) - unresolved,
        "unresolved": unresolved,
        "grown": [
            {
                "item_id": row["item"].item_id,
                "artist": row["item"].band_name,
                "title": row["item"].item_title,
                "url": row["item"]._data.get("item_url"),
                "have": row["local"],
                "num_tracks": row["remote"],
                "path": row["path"].relative_to(local_media.media_dir).as_posix(),
                "matched_by": row["matched_by"],
                "ambiguous": row["ambiguous"],
            }
            for row in grown
        ],
    }
    _write_json(out_path, data)
    log.info(
        f"Growth check: {len(grown)} of {data['checked']} albums hold fewer tracks than "
        f"bandcamp lists, {unresolved} could not be matched to a directory"
    )
    return data


def _read_json(path, default):
    path = Path(path)
    if not path.is_file():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path, data):
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def publish(candidates_path, status_path, holds_path, now=None):
    """Turn one run's candidates into the status file the morning report reads.

    A hold covers the track count it was made at: once bandcamp lists a different number
    the album is reported again. first_seen carries over from the previous status so the
    report can tell new from standing.
    """
    now = now or datetime.now()
    candidates = _read_json(candidates_path, None)
    if candidates is None:
        raise FileNotFoundError(candidates_path)
    holds = _read_json(holds_path, {})
    previous = _read_json(status_path, {})
    first_seen = {
        (r["item_id"], r["num_tracks"]): r.get("first_seen")
        for r in previous.get("grown", [])
    }
    grown, held = [], []
    for row in candidates["grown"]:
        hold = holds.get(str(row["item_id"]))
        if hold and hold["num_tracks"] == row["num_tracks"]:
            held.append({**row, "reason": hold["reason"]})
            continue
        key = (row["item_id"], row["num_tracks"])
        seen = first_seen.get(key) or now.date().isoformat()
        grown.append({**row, "first_seen": seen})
    status = {
        "generated": now.isoformat(timespec="seconds"),
        "checked": candidates["checked"],
        "unresolved": candidates["unresolved"],
        "grown": grown,
        "held": held,
    }
    _write_json(status_path, status)
    return status


def hold(item_id, reason, status_path, holds_path):
    """Stop reporting one album until bandcamp lists a different number of tracks."""
    status = _read_json(status_path, {})
    row = next((r for r in status.get("grown", []) if r["item_id"] == item_id), None)
    if row is None:
        raise ValueError(f"{item_id} is not in the grown list of {status_path}")
    holds = _read_json(holds_path, {})
    holds[str(item_id)] = {
        "artist": row["artist"],
        "title": row["title"],
        "num_tracks": row["num_tracks"],
        "reason": reason,
    }
    _write_json(holds_path, holds)
    status["grown"] = [r for r in status["grown"] if r["item_id"] != item_id]
    status.setdefault("held", []).append({**row, "reason": reason})
    _write_json(status_path, status)
    return row


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m bandcampsync.growth")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("publish", help="write the status file from a run's candidates")
    p.add_argument("candidates")
    p.add_argument("status")
    p.add_argument("holds")
    h = sub.add_parser("hold", help="park a false positive")
    h.add_argument("item_id", type=int)
    h.add_argument("--reason", required=True)
    h.add_argument("--status", default="N:/bandcampsync/growth.status.json")
    h.add_argument("--holds", default="N:/bandcampsync/growth-holds.json")
    args = parser.parse_args(argv)
    if args.cmd == "publish":
        status = publish(args.candidates, args.status, args.holds)
        print(
            f"growth: {len(status['grown'])} album(s) gained tracks, "
            f"{len(status['held'])} held, {status['checked']} checked"
        )
        return 0
    try:
        row = hold(args.item_id, args.reason, args.status, args.holds)
    except ValueError as e:
        print(e)
        return 1
    print(f"held {row['artist']} / {row['title']} at {row['num_tracks']} tracks")
    return 0


if __name__ == "__main__":
    sys.exit(main())
