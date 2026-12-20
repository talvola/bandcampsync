"""Run the collection sync somewhere that cannot see the media tree.

The same idea as skeleton.py (the label sweep), for bandcampsync in --dir-format zip mode.
LocalMedia decides "already downloaded" from names alone:

  - every directory at depth 1 and depth 2 of the media root (item_names), and
  - the text of bandcamp_item_id.txt in those directories (media), and
  - the ignore file, which is passed on its own, and

sync_item asks two questions of the filesystem: is the band's directory there
(get_path_for_zip_purchase), and is the target directory already there and non-empty.
So this manifest carries each depth-1 and depth-2 directory, its id-file text, and
whether it holds anything; build() recreates that, with one zero-byte placeholder in a
directory that would otherwise come out empty, so `any(iterdir())` answers as at home.

  export         (home)    one pass over N:, the same two levels LocalMedia indexes
  build          (remote)  recreate it under an empty directory
  collect        (remote)  stage every file that is not part of the skeleton
  merge-ignores  (home)    add the ids the remote run appended to the ignore file

Introduced 2026-12-06, after the home IP had been bot-checked on six mornings in seven
and the label sweep had already moved to AWS.

Each entry also carries its number of audio files, which nothing above needs: it is for the
growth check (growth.py), since the skeleton has no tracks to count.

Known difference: N: is case-insensitive and ext4 is not. Where a band directory exists
on N: in a different case from Bandcamp's band name, the remote run may file a new album
at the root instead of under it. Files never overwrite at home (see sync-aws.ps1).
"""

import json
import os
import sys
from pathlib import Path

from .media import LocalMedia
from .report import AUDIO_EXTENSIONS
from .skeleton import stage_new_files

MANIFEST_KIND = "collection"
MANIFEST_VERSION = 1
ID_FILE = LocalMedia.ITEM_INDEX_FILENAME
PLACEHOLDER = ".bcs-skeleton"


def _scan(path):
    """(subdirectory names, id-file text or None, non-empty, audio files) for one directory."""
    subdirs, id_text, nonempty, audio = [], None, False, 0
    try:
        with os.scandir(path) as it:
            for entry in it:
                nonempty = True
                try:
                    if entry.is_dir():
                        subdirs.append(entry.name)
                    elif os.path.splitext(entry.name)[1].lower() in AUDIO_EXTENSIONS:
                        audio += 1
                    elif entry.name == ID_FILE and entry.is_file():
                        # Verbatim, so LocalMedia parses (or rejects) exactly what it
                        # would at home.
                        with open(entry.path, "rt") as fh:
                            id_text = fh.read()
                except OSError:
                    continue
    except OSError:
        pass
    return subdirs, id_text, nonempty, audio


def _entry(id_text, nonempty, audio):
    entry = {}
    if id_text is not None:
        entry["id"] = id_text
    if nonempty:
        entry["nonempty"] = True
    if audio:
        entry["audio"] = audio
    return entry


def export_manifest(media_dir):
    """Describe the two directory levels LocalMedia._index_zip_format reads."""
    media_dir = Path(media_dir)
    dirs = {}
    with os.scandir(media_dir) as it:
        top = [e.name for e in it if e.is_dir()]
    for name in sorted(top):
        subdirs, id_text, nonempty, audio = _scan(media_dir / name)
        entry = _entry(id_text, nonempty, audio)
        children = {}
        for sub in sorted(subdirs):
            discs, sub_id, sub_nonempty, sub_audio = _scan(media_dir / name / sub)
            # Multi-disc albums under a label; one level down, as count_local_tracks.
            for disc in discs:
                sub_audio += _scan(media_dir / name / sub / disc)[3]
            children[sub] = _entry(sub_id, sub_nonempty, sub_audio)
        if children:
            entry["dirs"] = children
        dirs[name] = entry
    return {"kind": MANIFEST_KIND, "version": MANIFEST_VERSION, "dirs": dirs}


def track_counts(manifest):
    """{directory path under the media root: audio files in it and its subdirectories}."""
    counts = {}
    for name, entry in manifest["dirs"].items():
        total = entry.get("audio", 0)
        for sub, sub_entry in entry.get("dirs", {}).items():
            counts[f"{name}/{sub}"] = sub_entry.get("audio", 0)
            total += sub_entry.get("audio", 0)
        counts[name] = total
    return counts


def _skeleton_files(manifest):
    """{relpath: expected text, or None for a zero-byte placeholder} that build() makes."""
    known = {}

    def add(rel, entry, has_children):
        if "id" in entry:
            known[f"{rel}/{ID_FILE}"] = entry["id"]
        elif entry.get("nonempty") and not has_children:
            known[f"{rel}/{PLACEHOLDER}"] = None

    for name, entry in manifest["dirs"].items():
        children = entry.get("dirs", {})
        add(name, entry, bool(children))
        for sub, sub_entry in children.items():
            add(f"{name}/{sub}", sub_entry, False)
    return known


def build_skeleton(manifest, root):
    """Recreate the manifest under root. Returns the names that could not be made.

    ext4 caps a name at 255 bytes where NTFS allows 255 UTF-16 units, so a long CJK
    directory name can fail here; it is reported and that one album is invisible to
    the remote run (it would be re-downloaded and then refused at home as a conflict).
    """
    root = Path(root)
    failed = []
    for name, entry in manifest["dirs"].items():
        try:
            (root / name).mkdir(parents=True, exist_ok=True)
        except OSError as e:
            failed.append(f"{name}: {e}")
            continue
        for sub in entry.get("dirs", {}):
            try:
                (root / name / sub).mkdir(exist_ok=True)
            except OSError as e:
                failed.append(f"{name}/{sub}: {e}")
    for rel, text in _skeleton_files(manifest).items():
        path = root / rel
        if not path.parent.is_dir():
            continue
        with open(path, "w", encoding="utf-8", newline="") as fh:
            if text is not None:
                fh.write(text)
    return failed


def collect_changes(manifest, root, stage):
    """Stage every file the run added under stage/, with Windows-safe names.

    A sync only ever adds files, so unlike the label sweep nothing is listed as deleted.
    """
    return {"files": stage_new_files(root, stage, _skeleton_files(manifest))}


def _id_of(line):
    head = line.split("#")[0].strip()
    try:
        return int(head)
    except ValueError:
        return None


def merge_ignores(home_path, pushed_path, returned_path):
    """Add the id lines the remote run appended to the home ignore file.

    pushed_path is the copy that was uploaded, returned_path what came back. The remote
    run inserts each download's line just below the delimiter (Ignores.add); anything
    else in the file is Erik's and stays as the home copy has it, even if it was edited
    while the run was away. Lines go in below the delimiter in the order the run wrote
    them, which keeps the file newest-first. Returns the ids added.
    """

    def read(p):
        with open(p, "rt", encoding="utf-8") as fh:
            return fh.read().splitlines()

    pushed_ids = {i for i in map(_id_of, read(pushed_path)) if i is not None}
    new_lines = [
        line
        for line in read(returned_path)
        if _id_of(line) is not None and _id_of(line) not in pushed_ids
    ]
    home = read(home_path)
    home_ids = {i for i in map(_id_of, home) if i is not None}
    new_lines = [line for line in new_lines if _id_of(line) not in home_ids]
    if not new_lines:
        return []
    from .ignores import DELIMITER_REGEX

    at = next(
        (i + 1 for i, line in enumerate(home) if DELIMITER_REGEX.match(line)), None
    )
    if at is None:
        home += [
            "",
            "# IDs of items already downloaded will be automatically added below this line.",
            "# =========================================================",
        ]
        at = len(home)
    merged = home[:at] + new_lines + home[at:]
    tmp = f"{home_path}.tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as fh:
        fh.write("\n".join(merged) + "\n")
    os.replace(tmp, home_path)
    return [_id_of(line) for line in new_lines]


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    usage = (
        "usage: python -m bandcampsync.collskeleton export <media_dir> <out.json>\n"
        "       python -m bandcampsync.collskeleton build <manifest.json> <root>\n"
        "       python -m bandcampsync.collskeleton collect <manifest.json> <root> <stage> <changes.json>\n"
        "       python -m bandcampsync.collskeleton merge-ignores <home> <pushed> <returned>"
    )
    cmd, args = (argv[0], argv[1:]) if argv else ("", [])
    if cmd == "export" and len(args) == 2:
        manifest = export_manifest(args[0])
        Path(args[1]).write_text(
            json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
        )
        subs = sum(len(e.get("dirs", {})) for e in manifest["dirs"].values())
        print(
            f"exported {len(manifest['dirs'])} top-level and {subs} second-level directories"
        )
        return 0
    if cmd == "merge-ignores" and len(args) == 3:
        added = merge_ignores(*args)
        print(f"merged {len(added)} new id(s) into the ignore file")
        return 0
    if cmd in ("build", "collect") and len(args) >= 2:
        manifest = json.loads(Path(args[0]).read_text(encoding="utf-8"))
        if (
            manifest.get("kind") != MANIFEST_KIND
            or manifest.get("version") != MANIFEST_VERSION
        ):
            print(f"not a collection manifest v{MANIFEST_VERSION}")
            return 2
        if cmd == "build" and len(args) == 2:
            failed = build_skeleton(manifest, args[1])
            for line in failed:
                print(f"skipped: {line}")
            print(f"built skeleton, {len(failed)} name(s) skipped")
            return 0
        if cmd == "collect" and len(args) == 4:
            changes = collect_changes(manifest, args[1], args[2])
            Path(args[3]).write_text(
                json.dumps(changes, ensure_ascii=False, indent=1), encoding="utf-8"
            )
            print(f"collected {len(changes['files'])} new file(s)")
            return 0
    print(usage)
    return 2


if __name__ == "__main__":
    sys.exit(main())
