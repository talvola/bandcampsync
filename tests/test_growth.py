import json
from datetime import datetime

import pytest

from bandcampsync import collskeleton, growth
from bandcampsync.bandcamp import BandcampItem
from bandcampsync.ignores import Ignores
from bandcampsync.media import LocalMedia

IGNORE_FILE = """# mine
50  # Not / Music

# downloaded below
# =========================================================
1  # Kekal / Kanata
"""


def _item(item_id, band, title, tracks, preorder=False):
    return BandcampItem(
        {
            "item_id": item_id,
            "band_name": band,
            "item_title": title,
            "num_streamable_tracks": tracks,
            "is_preorder": preorder,
            "folder_suffix": "",
            "item_url": f"https://x.bandcamp.com/album/{item_id}",
        }
    )


def _album(root, rel, flacs):
    d = root / rel
    d.mkdir(parents=True)
    for i in range(flacs):
        (d / f"{i + 1:02d} T.flac").write_bytes(b"x")
    (d / "cover.jpg").write_bytes(b"x")
    return d


@pytest.fixture
def ignores(tmp_path):
    path = tmp_path / "ignore"
    path.write_text(IGNORE_FILE, encoding="utf-8")
    return Ignores(ign_file_path=str(path), ign_patterns="")


def _index(root, ignores):
    return LocalMedia(
        media_dir=root,
        ignores=ignores,
        skip_item_index=False,
        sync_ignore_file=False,
        dir_format="zip",
    )


def test_ids_above_the_delimiter_are_manual(ignores):
    assert ignores.ids == {50, 1}
    assert ignores.manual_ids == {50}


def test_finds_growth_in_an_album_the_sync_recorded_as_ignored(tmp_path, ignores):
    """The sync writes finished downloads to the ignore file; they still get checked."""
    media = tmp_path / "media"
    _album(media, "Kekal - Kanata", 5)
    _album(media, "Not - Music", 1)
    data = growth.write_candidates(
        [
            _item(1, "Kekal", "Kanata", 6),
            _item(50, "Not", "Music", 9),
            _item(3, "Pre", "Order", 9, preorder=True),
        ],
        _index(media, ignores),
        ignores,
        "zip",
        tmp_path / "out.json",
    )
    assert [(r["item_id"], r["have"], r["num_tracks"]) for r in data["grown"]] == [
        (1, 5, 6)
    ]
    assert json.loads((tmp_path / "out.json").read_text(encoding="utf-8")) == data


def test_skeleton_run_gives_the_same_answer_as_home(tmp_path, ignores):
    media = tmp_path / "media"
    _album(media, "Kekal - Kanata", 5)
    _album(media, "Label/A - Full", 4)
    _album(media, "Label/B - Short", 2)
    for rel in ("C - Discs/CD1", "C - Discs/CD2", "Label/D - Discs/CD1"):
        _album(media, rel, 3)
    purchases = [
        _item(1, "Kekal", "Kanata", 6),
        _item(2, "A", "Full", 4),
        _item(3, "B", "Short", 5),
        _item(4, "C", "Discs", 6),
        _item(5, "D", "Discs", 4),
    ]
    manifest = json.loads(json.dumps(collskeleton.export_manifest(media)))
    skel = tmp_path / "skel"
    skel.mkdir()
    collskeleton.build_skeleton(manifest, skel)

    home = growth.write_candidates(
        purchases, _index(media, ignores), ignores, "zip", tmp_path / "h.json"
    )
    away = growth.write_candidates(
        purchases,
        _index(skel, ignores),
        ignores,
        "zip",
        tmp_path / "a.json",
        counts=collskeleton.track_counts(manifest),
    )
    assert home == away
    assert {r["item_id"] for r in home["grown"]} == {1, 3, 5}


def _candidates(tmp_path, num_tracks):
    row = {"item_id": 1, "artist": "Kekal", "title": "Kanata", "have": 5}
    path = tmp_path / "cand.json"
    path.write_text(
        json.dumps(
            {
                "checked": 1,
                "unresolved": 0,
                "grown": [{**row, "num_tracks": num_tracks}],
            }
        )
    )
    return path


def test_publish_keeps_first_seen_and_hold_lasts_until_the_count_changes(tmp_path):
    status, holds = tmp_path / "status.json", tmp_path / "holds.json"
    growth.publish(_candidates(tmp_path, 6), status, holds, datetime(2026, 12, 20))
    s = growth.publish(_candidates(tmp_path, 6), status, holds, datetime(2026, 12, 21))
    assert s["grown"][0]["first_seen"] == "2026-12-20"

    growth.hold(1, "listed twice", status, holds)
    assert json.loads(status.read_text(encoding="utf-8"))["grown"] == []
    s = growth.publish(_candidates(tmp_path, 6), status, holds, datetime(2026, 12, 22))
    assert s["grown"] == [] and s["held"][0]["reason"] == "listed twice"

    s = growth.publish(_candidates(tmp_path, 7), status, holds, datetime(2026, 12, 23))
    assert s["grown"][0]["first_seen"] == "2026-12-23" and s["held"] == []


def test_hold_rejects_an_unknown_id(tmp_path):
    with pytest.raises(ValueError):
        growth.hold(9, "x", tmp_path / "s.json", tmp_path / "h.json")


def test_a_failing_check_does_not_fail_the_sync(mocker, tmp_path):
    import bandcampsync

    mocker.patch("bandcampsync.Syncer")
    mocker.patch("bandcampsync.growth.write_candidates", side_effect=OSError("disk"))
    assert bandcampsync.do_sync(
        "", tmp_path, "flac", None, None, "", None, growth_file=tmp_path / "g.json"
    )


def test_title_match_needs_the_artist_or_label_to_agree(tmp_path, ignores):
    """Two albums called Collection: only the artist's own folder may be counted."""
    media = tmp_path / "media"
    _album(media, "BLEED - COLLECTION", 1)
    _album(media, "Solarscapes - Collection", 3)
    _album(media, "Some Label/Real Artist - Comp", 2)
    data = growth.write_candidates(
        [
            _item(10, "Solarscapes", "COLLECTION", 5),
            _item(11, "Some Label", "Comp", 4),
            _item(12, "Nobody", "Collection", 9),
        ],
        _index(media, ignores),
        ignores,
        "zip",
        tmp_path / "out.json",
    )
    assert {r["item_id"]: r["path"] for r in data["grown"]} == {
        10: "Solarscapes - Collection",
        11: "Some Label/Real Artist - Comp",
    }
    assert data["unresolved"] == 1
