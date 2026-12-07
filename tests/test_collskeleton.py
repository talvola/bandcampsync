import json
import sys

import pytest

from bandcampsync import collskeleton
from bandcampsync.bandcamp import BandcampItem
from bandcampsync.ignores import Ignores
from bandcampsync.media import LocalMedia


def _media(tmp_path):
    """A small zip-format tree: root albums, a label dir, a bad id file, an empty dir."""
    m = tmp_path / "media"
    root_album = m / "Artist - Album"
    root_album.mkdir(parents=True)
    (root_album / "01 Song.flac").write_bytes(b"x" * 10)
    (root_album / "bandcamp_item_id.txt").write_text("111\n")
    no_id = m / "Other - Record"
    no_id.mkdir()
    (no_id / "01 Track.flac").write_bytes(b"x")
    label = m / "Some Label"
    (label / "A - Comp").mkdir(parents=True)
    (label / "A - Comp" / "bandcamp_item_id.txt").write_text("222\n")
    (label / "A - Comp" / "cover.jpg").write_bytes(b"x")
    (label / "B - Hand Downloaded").mkdir()
    (label / "B - Hand Downloaded" / "01.flac").write_bytes(b"x")
    (label / "Broken").mkdir()
    (label / "Broken" / "bandcamp_item_id.txt").write_text("None\n")
    (m / "Empty Dir").mkdir()
    (m / ".bandcamp-ignore").write_text("# top-level files are not indexed\n")
    return m


def _index(path):
    lm = LocalMedia(
        media_dir=path,
        ignores=Ignores(ign_file_path=None, ign_patterns=""),
        skip_item_index=False,
        sync_ignore_file=False,
        dir_format="zip",
    )
    return lm


def _roundtrip(tmp_path):
    media = _media(tmp_path)
    manifest = json.loads(json.dumps(collskeleton.export_manifest(media)))
    skel = tmp_path / "skel"
    skel.mkdir()
    assert collskeleton.build_skeleton(manifest, skel) == []
    return media, manifest, skel


def test_local_media_sees_the_same_collection(tmp_path):
    media, _, skel = _roundtrip(tmp_path)
    real, fake = _index(media), _index(skel)
    assert {k: v.relative_to(media) for k, v in real.media.items()} == {
        k: v.relative_to(skel) for k, v in fake.media.items()
    }
    assert real.item_names == fake.item_names
    assert real.ambiguous_names == fake.ambiguous_names


def test_target_directory_checks_answer_the_same(tmp_path):
    media, _, skel = _roundtrip(tmp_path)
    for rel in [
        "Artist - Album",
        "Other - Record",
        "Some Label/B - Hand Downloaded",
        "Some Label/A - Comp",
        "Some Label",
        "Empty Dir",
    ]:
        for base in (media, skel):
            assert (base / rel).is_dir()
        assert any((media / rel).iterdir()) == any((skel / rel).iterdir()), rel
    item = BandcampItem({"item_id": 9, "band_name": "Some Label", "item_title": "X"})
    assert _index(skel).get_path_for_zip_purchase(item, "C - X.zip").relative_to(
        skel
    ) == _index(media).get_path_for_zip_purchase(item, "C - X.zip").relative_to(media)


@pytest.mark.skipif(sys.platform == "win32", reason="needs a case-sensitive filesystem")
def test_directories_differing_only_in_case_stay_apart(tmp_path):
    # The NAS really holds both "Psychedelic Source Records" and "psychedelic source
    # records"; the instance's ext4 must keep both, as the home index sees both.
    m = tmp_path / "media"
    for label in ("Psychedelic Source Records", "psychedelic source records"):
        (m / label / "X - Y").mkdir(parents=True)
        (m / label / "X - Y" / "bandcamp_item_id.txt").write_text("5\n")
    skel = tmp_path / "skel"
    collskeleton.build_skeleton(collskeleton.export_manifest(m), skel)
    assert _index(m).item_names == _index(skel).item_names
    assert _index(skel).ambiguous_names == {"X - Y"}


def test_untouched_skeleton_collects_nothing(tmp_path):
    _, manifest, skel = _roundtrip(tmp_path)
    assert collskeleton.collect_changes(manifest, skel, tmp_path / "stage") == {
        "files": []
    }


def test_a_download_is_staged_whole(tmp_path):
    _, manifest, skel = _roundtrip(tmp_path)
    new = skel / "Some Label" / "D - New"
    new.mkdir()
    (new / "01 Hit.flac").write_bytes(b"audio")
    (skel / "Solo - Track").mkdir()
    (skel / "Solo - Track" / "Solo - Track.flac").write_bytes(b"t")
    stage = tmp_path / "stage"
    changes = collskeleton.collect_changes(manifest, skel, stage)
    assert changes["files"] == [
        "Solo - Track/Solo - Track.flac",
        "Some Label/D - New/01 Hit.flac",
    ]
    assert (stage / "Some Label" / "D - New" / "01 Hit.flac").read_bytes() == b"audio"


def test_cli_roundtrip(tmp_path):
    media = _media(tmp_path)
    man, skel = tmp_path / "m.json", tmp_path / "skel"
    assert collskeleton.main(["export", str(media), str(man)]) == 0
    assert collskeleton.main(["build", str(man), str(skel)]) == 0
    (skel / "New - One").mkdir()
    (skel / "New - One" / "a.flac").write_bytes(b"a")
    out = tmp_path / "changes.json"
    assert (
        collskeleton.main(
            ["collect", str(man), str(skel), str(tmp_path / "st"), str(out)]
        )
        == 0
    )
    assert json.loads(out.read_text(encoding="utf-8")) == {
        "files": ["New - One/a.flac"]
    }


IGNORE = """# Erik's notes
12345  # a submission form

# IDs of items already downloaded will be automatically added below this line.
# =========================================================
900  # Old / Album
800  # Older / Album
"""


def test_merge_ignores_adds_only_what_the_run_appended(tmp_path):
    pushed = tmp_path / "pushed"
    pushed.write_text(IGNORE, encoding="utf-8")
    returned = tmp_path / "returned"
    returned.write_text(
        IGNORE.replace("=\n900", "=\n1001  # New / Two\n1000  # New / One\n900"),
        encoding="utf-8",
    )
    home = tmp_path / "home"
    # Erik edited the home copy while the run was away: that edit must survive.
    home.write_text(
        IGNORE.replace("# Erik's notes\n", "# Erik's notes\n67890  # added by hand\n"),
        encoding="utf-8",
    )
    assert collskeleton.merge_ignores(home, pushed, returned) == [1001, 1000]
    lines = home.read_text(encoding="utf-8").splitlines()
    assert "67890  # added by hand" in lines
    d = lines.index("# =========================================================")
    assert lines[d + 1 : d + 4] == [
        "1001  # New / Two",
        "1000  # New / One",
        "900  # Old / Album",
    ]
    # Idempotent: a second merge (a recovery repeating the pull) adds nothing.
    assert collskeleton.merge_ignores(home, pushed, returned) == []
    ids = Ignores(ign_file_path=str(home), ign_patterns="").ids
    assert {1001, 1000, 900, 800, 12345, 67890} == ids
