"""The remote sweep must see exactly what a local sweep would, from the manifest alone."""

import json
import os
import zipfile
from types import SimpleNamespace

import pytest

from bandcampsync import skeleton
from bandcampsync.freedownload import extract_missing
from bandcampsync.freesync import LabelIndex, count_audio_files
from bandcampsync.labelconfig import LabelSpec

ALBUM = "PRF - March 2026 Tribute"


def _media(tmp_path):
    media = tmp_path / "media"
    plain = media / "Plain Label"
    (plain / "A - First").mkdir(parents=True)
    (plain / "A - First" / "bandcamp_item_id.txt").write_text("11\n")
    (plain / "A - First" / "A - First - 01 Song.flac").write_bytes(b"real audio")
    (plain / "B - Hand Downloaded").mkdir()  # no id file
    (plain / "C - Broken").mkdir()
    (plain / "C - Broken" / "bandcamp_item_id.txt").write_text("None\n")
    grow = media / "Growing" / ALBUM
    (grow / "CD2").mkdir(parents=True)
    (grow / "bandcamp_item_id.txt").write_text("22\n")
    (grow / "cover.jpg").write_bytes(b"jpg")
    (grow / f"{ALBUM} - 01 Opener.flac").write_bytes(b"x" * 10)
    (grow / f"{ALBUM} - 02 Closer.flac").write_bytes(b"x" * 10)
    (grow / "CD2" / "bonus.flac").write_bytes(b"x")
    os.utime(grow, (1_700_000_000, 1_700_000_000))
    config = SimpleNamespace(
        media_dir=media,
        labels=[
            LabelSpec(name="Plain Label", url="https://p.bandcamp.com"),
            LabelSpec(
                name="Growing",
                url="https://g.bandcamp.com",
                match={"watch_growth": True, "auto_repair": True},
            ),
            LabelSpec(name="Not On Disk", url="https://n.bandcamp.com"),
        ],
    )
    return config


def _roundtrip(tmp_path):
    config = _media(tmp_path)
    manifest = json.loads(json.dumps(skeleton.export_manifest(config)))
    root = tmp_path / "skel"
    assert skeleton.build_skeleton(manifest, root) == []
    return config, manifest, root


def test_label_index_sees_the_same_collection(tmp_path):
    config, _manifest, root = _roundtrip(tmp_path)
    for name in ("Plain Label", "Growing"):
        local, remote = LabelIndex(config.media_dir, name), LabelIndex(root, name)
        assert remote.by_id == local.by_id
        assert remote.by_title == local.by_title
    assert not (root / "Not On Disk").exists()


def test_growth_check_counts_the_same(tmp_path):
    config, _manifest, root = _roundtrip(tmp_path)
    rel = f"Growing/{ALBUM}"
    assert (
        count_audio_files(root / rel) == count_audio_files(config.media_dir / rel) == 3
    )
    # Only watch_growth labels carry filenames; the rest need just the id file.
    assert count_audio_files(root / "Plain Label" / "A - First") == 0
    assert (root / rel).stat().st_mtime == 1_700_000_000


def test_untouched_skeleton_collects_nothing(tmp_path):
    _config, manifest, root = _roundtrip(tmp_path)
    changes = skeleton.collect_changes(manifest, root, tmp_path / "stage")
    assert changes == {"files": [], "deleted": []}


def test_a_repair_on_placeholders_yields_the_real_delta(tmp_path):
    _config, manifest, root = _roundtrip(tmp_path)
    album = root / "Growing" / ALBUM
    archive = tmp_path / "a.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr(f"{ALBUM} - 01 Opener.flac", b"o")
        zf.writestr(f"{ALBUM} - 02 Inserted.flac", b"new")
        zf.writestr(f"{ALBUM} - 03 Closer.flac", b"renumbered")
        zf.writestr("cover.jpg", b"jpg")
    added = extract_missing(archive, album, append_only=True)
    assert added == [f"{ALBUM} - 02 Inserted.flac"]

    stage = tmp_path / "stage"
    changes = skeleton.collect_changes(manifest, root, stage)
    assert changes["files"] == [
        f"Growing/{ALBUM}/{ALBUM} - 02 Inserted.flac",
        f"Growing/{ALBUM}/{ALBUM} - 03 Closer.flac",
    ]
    assert changes["deleted"] == [f"Growing/{ALBUM}/{ALBUM} - 02 Closer.flac"]
    assert (stage / changes["files"][1]).read_bytes() == b"renumbered"


def test_a_new_album_is_staged_whole(tmp_path):
    _config, manifest, root = _roundtrip(tmp_path)
    new = root / "Plain Label" / "D - New"
    new.mkdir()
    (new / "bandcamp_item_id.txt").write_text("33\n")
    (new / "D - New - 01 x.flac").write_bytes(b"a")
    changes = skeleton.collect_changes(manifest, root, tmp_path / "stage")
    assert changes["files"] == [
        "Plain Label/D - New/D - New - 01 x.flac",
        "Plain Label/D - New/bandcamp_item_id.txt",
    ]
    assert changes["deleted"] == []


@pytest.mark.skipif(os.name == "nt", reason="Windows cannot create these names")
def test_names_windows_refuses_are_staged_translated(tmp_path):
    _config, manifest, root = _roundtrip(tmp_path)
    new = root / "Plain Label" / "D - New?"
    new.mkdir()
    (new / "01 a: b.flac").write_bytes(b"a")
    changes = skeleton.collect_changes(manifest, root, tmp_path / "stage")
    assert changes["files"] == ["Plain Label/D - New_/01 a_ b.flac"]


def test_windows_safe_matches_zipfile():
    assert skeleton.windows_safe('a/b: c?/d "e".flac') == "a/b_ c_/d _e_.flac"
    assert skeleton.windows_safe("dir. /x ") == "dir/x"


def test_cli_roundtrip(tmp_path):
    config = _media(tmp_path)
    cfg = tmp_path / "labels.yaml"
    cfg.write_text(
        "defaults:\n  media_dir: elsewhere\nlabels:\n"
        "  - name: Growing\n    url: https://g.bandcamp.com\n"
        "    match: {watch_growth: true}\n"
    )
    out = tmp_path / "m.json"
    assert skeleton.main(["export", str(cfg), str(config.media_dir), str(out)]) == 0
    assert list(json.loads(out.read_text(encoding="utf-8"))["labels"]) == ["Growing"]
    assert skeleton.main(["build", str(out), str(tmp_path / "s")]) == 0
    changes = tmp_path / "c.json"
    args = [
        "collect",
        str(out),
        str(tmp_path / "s"),
        str(tmp_path / "st"),
        str(changes),
    ]
    assert skeleton.main(args) == 0
    assert json.loads(changes.read_text(encoding="utf-8")) == {
        "files": [],
        "deleted": [],
    }
