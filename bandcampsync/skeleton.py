"""Run the label sweep somewhere that cannot see the media tree.

bandcampfree decides everything about the local collection from NAMES: LabelIndex reads
directory names and bandcamp_item_id.txt, count_audio_files counts filenames, and
extract_missing (auto-repair) compares filenames against the archive. No decision ever
reads an audio file's contents. So a sweep on another machine does not need the 2 TB tree,
only its shape - which is what this module carries:

  export   (home)    walk each configured label directory on the NAS and write a
                     manifest: every album directory, its id file, and - for watch_growth
                     labels, whose repairs compare track names - every filename in it.
  build    (remote)  recreate that shape under an empty directory: real directory names,
                     real id files, zero-byte placeholders for the tracks, original mtimes.
                     The unchanged bandcampfree then runs against it as its media_dir.
  collect  (remote)  after the run, stage what is NEW (downloaded albums, tracks a repair
                     added) for upload, and list manifest files that are GONE (the
                     renumbered tracks a repair replaced) so home can delete them.

Introduced 2026-12-04, when Bandcamp's bot check kept blocking the home IP and the sweep
moved to AWS. Home connects out to AWS only; nothing ever connects into the home network.
"""

import json
import os
import shutil
import sys
from pathlib import Path

from .freesync import ITEM_INDEX_FILENAME
from .labelconfig import load_config
from .media import clean_label_dir_name

MANIFEST_VERSION = 1
# Python's zipfile replaces these when extracting on Windows, and Windows refuses them in
# a filename. Extracting on Linux keeps them, so a file name has to be translated the same
# way before it can land on the NAS. Mirrors zipfile.ZipFile._sanitize_windows_name.
_WINDOWS_ILLEGAL = str.maketrans(':<>|"?*', "_______")


def windows_safe(relpath):
    """A POSIX relative path made creatable on Windows, as zipfile does on extract."""
    parts = (p.translate(_WINDOWS_ILLEGAL).rstrip(" .") for p in relpath.split("/"))
    return "/".join(p for p in parts if p)


def _files_one_level(album_dir):
    """Every file in an album directory, plus one level of subdirectories (multi-disc).

    Same depth as freesync.count_audio_files, which is what the growth check counts with.
    """
    out = []
    for child in album_dir.iterdir():
        if child.is_file():
            out.append(child.name)
        elif child.is_dir():
            try:
                out.extend(
                    f"{child.name}/{f.name}" for f in child.iterdir() if f.is_file()
                )
            except OSError:
                continue
    return sorted(out)


def export_manifest(config):
    """Describe every configured label directory under config.media_dir."""
    media = Path(config.media_dir)
    full_names = {
        clean_label_dir_name(s.name)
        for s in config.labels
        if s.match.get("watch_growth")
    }
    labels = {}
    for spec in config.labels:
        name = clean_label_dir_name(spec.name)
        label_dir = media / name
        if name in labels or not label_dir.is_dir():
            continue
        full = name in full_names
        dirs = {}
        for child in label_dir.iterdir():
            if not child.is_dir():
                continue
            entry = {"mtime": child.stat().st_mtime}
            id_file = child / ITEM_INDEX_FILENAME
            if id_file.is_file():
                try:
                    # Verbatim, so LabelIndex parses (or rejects) exactly what it would at home.
                    entry["id"] = id_file.read_text()
                except OSError:
                    pass
            if full:
                entry["files"] = _files_one_level(child)
            dirs[child.name] = entry
        labels[name] = {"mtime": label_dir.stat().st_mtime, "full": full, "dirs": dirs}
    return {"version": MANIFEST_VERSION, "labels": labels}


def _known_files(manifest):
    """{relpath: expected id-file text or None} for every file build() creates."""
    known = {}
    for lname, lab in manifest["labels"].items():
        for dname, entry in lab["dirs"].items():
            if "id" in entry:
                known[f"{lname}/{dname}/{ITEM_INDEX_FILENAME}"] = entry["id"]
            for rel in entry.get("files", ()):
                known.setdefault(f"{lname}/{dname}/{rel}", None)
    return known


def build_skeleton(manifest, root):
    """Recreate the manifest's directory shape under root. Returns names it could not make.

    A name can be legal on Windows and not here: ext4 caps a name at 255 BYTES, NTFS at
    255 UTF-16 units, so a long Japanese track title may not fit. Such a placeholder is
    skipped and reported - it only affects the repair comparison for that one file.
    """
    root = Path(root)
    failed = []
    for lname, lab in manifest["labels"].items():
        label_dir = root / lname
        label_dir.mkdir(parents=True, exist_ok=True)
        for dname, entry in lab["dirs"].items():
            album = label_dir / dname
            try:
                album.mkdir(exist_ok=True)
            except OSError as e:
                failed.append(f"{lname}/{dname}: {e}")
                continue
            made = []
            if "id" in entry:
                id_file = album / ITEM_INDEX_FILENAME
                with open(id_file, "w", encoding="utf-8", newline="") as fh:
                    fh.write(entry["id"])
                made.append(id_file)
            for rel in entry.get("files", ()):
                path = album / rel
                if path.exists():
                    continue
                try:
                    path.parent.mkdir(exist_ok=True)
                    path.touch()
                    made.append(path)
                except OSError as e:
                    failed.append(f"{lname}/{dname}/{rel}: {e}")
            stamp = (entry["mtime"], entry["mtime"])
            for path in made:
                os.utime(path, stamp)
            for sub in {p.parent for p in made if p.parent != album}:
                os.utime(sub, stamp)
            os.utime(album, stamp)
        os.utime(label_dir, (lab["mtime"], lab["mtime"]))
    return failed


def collect_changes(manifest, root, stage):
    """Stage new files under stage/ (Windows-safe names) and list removed ones.

    New means: not in the manifest, or an id file whose text changed, or a placeholder
    that now has content (extract_missing never overwrites, so that should not happen,
    but if it does the content is the real file). Staged by hard link, so it costs no
    space. Returns {"files": [...], "deleted": [...]} with POSIX relative paths, the files
    under their Windows-safe names.
    """
    known = _known_files(manifest)
    seen = set()
    files = stage_new_files(root, stage, known, seen)
    deleted = sorted(rel for rel in known if rel not in seen)
    return {"files": files, "deleted": deleted}


def stage_new_files(root, stage, known, seen=None):
    """Hard-link every file under root that build() did not make into stage/.

    known maps each skeleton file to its expected text, or None for a zero-byte
    placeholder. Returns the staged POSIX paths (Windows-safe), sorted; fills seen with
    every relative path found, when given. Shared with collskeleton.
    """
    root, stage = Path(root), Path(stage)
    seen = set() if seen is None else seen
    files = []
    for dirpath, _dirnames, filenames in os.walk(root):
        for fname in filenames:
            path = Path(dirpath) / fname
            rel = path.relative_to(root).as_posix()
            seen.add(rel)
            if rel in known:
                expected = known[rel]
                if expected is not None:
                    if path.read_text(encoding="utf-8") == expected:
                        continue
                elif path.stat().st_size == 0:
                    continue
            safe = windows_safe(rel)
            target = stage / safe
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.link(path, target)
            except OSError:
                shutil.copy2(path, target)
            files.append(safe)
    return sorted(files)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    usage = (
        "usage: python -m bandcampsync.skeleton export <labels.yaml> <media_dir> <out.json>\n"
        "       python -m bandcampsync.skeleton build <manifest.json> <root>\n"
        "       python -m bandcampsync.skeleton collect <manifest.json> <root> <stage> <changes.json>"
    )
    if not argv:
        print(usage)
        return 2
    cmd, args = argv[0], argv[1:]
    if cmd == "export" and len(args) == 3:
        config = load_config(args[0])
        config.media_dir = Path(args[1])
        manifest = export_manifest(config)
        Path(args[2]).write_text(
            json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
        )
        dirs = sum(len(lab["dirs"]) for lab in manifest["labels"].values())
        print(
            f"exported {len(manifest['labels'])} label directories, {dirs} album directories"
        )
        return 0
    if cmd in ("build", "collect") and len(args) >= 2:
        manifest = json.loads(Path(args[0]).read_text(encoding="utf-8"))
        if manifest.get("version") != MANIFEST_VERSION:
            print(f"unsupported manifest version {manifest.get('version')!r}")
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
            print(
                f"collected {len(changes['files'])} new file(s), "
                f"{len(changes['deleted'])} removed"
            )
            return 0
    print(usage)
    return 2


if __name__ == "__main__":
    sys.exit(main())
