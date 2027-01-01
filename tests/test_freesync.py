import time
from datetime import datetime, timedelta, timezone

from bandcampsync.labels import DiscoEntry, FreeAlbum
from bandcampsync.labelconfig import LabelSpec, prefilter
from bandcampsync.freesync import (
    EMPTY_RECHECK_HOURS,
    FreeState,
    LabelIndex,
    RECHECK_DAYS,
    resolve_cutoff,
)


def _album(**kwargs):
    defaults = dict(
        item_id=42,
        title="Atmospheric Progressive #021 (Free Download)",
        artist="Various Artists",
        url="https://example.bandcamp.com/album/test",
        price=0.0,
        is_set_price=False,
        require_email=True,
        free_download=False,
        num_tracks=30,
    )
    defaults.update(kwargs)
    return FreeAlbum(**defaults)


# --- prefilter: reject on cheap metadata before spending a request ---


def test_prefilter_rejects_wrong_artist():
    entry = DiscoEntry(item_id=1, item_type="a", title="Daydreams", artist="Magros")
    keep, reason = prefilter(entry, {"various_artists": True})
    assert keep is False
    assert "Magros" in reason


def test_prefilter_keeps_various_artists():
    entry = DiscoEntry(item_id=1, item_type="a", title="Comp", artist="Various Artists")
    keep, _ = prefilter(entry, {"various_artists": True})
    assert keep is True


def test_prefilter_passes_rules_it_cannot_evaluate():
    """track_artists_vary needs track data, so it must not reject at prefilter time."""
    entry = DiscoEntry(item_id=1, item_type="a", title="Comp", artist="Tadpole Records")
    keep, _ = prefilter(entry, {"track_artists_vary": True, "title_separator": " : "})
    assert keep is True


def test_prefilter_keeps_when_artist_unknown():
    """An empty artist must not be rejected; fall through to the full check."""
    entry = DiscoEntry(item_id=1, item_type="a", title="Comp", artist="")
    keep, _ = prefilter(entry, {"various_artists": True})
    assert keep is True


def test_prefilter_title_regex():
    entry = DiscoEntry(item_id=1, item_type="a", title="Winter Sampler 2021")
    assert prefilter(entry, {"title_regex": "Sampler"})[0] is True
    assert prefilter(entry, {"title_regex": "Compilation"})[0] is False


# --- scan cutoff ---


class _Index:
    def __init__(self, mtime=None):
        self._mtime = mtime

    def newest_mtime(self):
        return self._mtime


def _spec(**kwargs):
    defaults = dict(name="L", url="https://l.bandcamp.com/")
    defaults.update(kwargs)
    return LabelSpec(**defaults)


def test_first_scan_has_no_cutoff(tmp_path):
    """The first scan of a label must examine everything, to catch up on manual gaps."""
    state = FreeState(tmp_path / "s.json")
    cutoff, why = resolve_cutoff(
        _spec(), state, _Index(datetime.now(timezone.utc)), False
    )
    assert cutoff is None
    assert "first scan" in why


def test_full_scan_overrides_cutoff(tmp_path):
    state = FreeState(tmp_path / "s.json")
    state.label("L")["first_scan_done"] = True
    cutoff, why = resolve_cutoff(
        _spec(), state, _Index(datetime.now(timezone.utc)), True
    )
    assert cutoff is None
    assert "full scan" in why


def test_subsequent_scan_uses_recorded_release_date(tmp_path):
    state = FreeState(tmp_path / "s.json")
    state.label("L")["first_scan_done"] = True
    seen = datetime(2026, 7, 3, tzinfo=timezone.utc)
    state.label("L")["newest_release_seen"] = int(seen.timestamp())
    cutoff, why = resolve_cutoff(_spec(), state, _Index(None), False)
    assert cutoff == seen
    assert "already examined" in why


def test_recorded_release_date_beats_disk_mtime(tmp_path):
    """File mtime must not win: downloading anything updates it, which would push the
    cutoff past older releases that were never fetched."""
    state = FreeState(tmp_path / "s.json")
    state.label("L")["first_scan_done"] = True
    seen = datetime(2025, 4, 21, tzinfo=timezone.utc)
    state.label("L")["newest_release_seen"] = int(seen.timestamp())
    fresh_mtime = datetime(2026, 7, 20, tzinfo=timezone.utc)
    cutoff, _ = resolve_cutoff(_spec(), state, _Index(fresh_mtime), False)
    assert cutoff == seen


def test_disk_mtime_used_only_as_fallback(tmp_path):
    state = FreeState(tmp_path / "s.json")
    state.label("L")["first_scan_done"] = True
    mtime = datetime(2026, 5, 24, tzinfo=timezone.utc)
    cutoff, why = resolve_cutoff(_spec(), state, _Index(mtime), False)
    assert cutoff == mtime
    assert "newest local file" in why


def test_pending_survives_state_roundtrip(tmp_path):
    """A wanted-but-not-downloaded album must not be forgotten between runs."""
    path = tmp_path / "s.json"
    state = FreeState(path)
    state.pending[760931394] = "Future Avenue"
    state.save()
    assert FreeState(path).pending == {760931394: "Future Avenue"}


def test_configured_since_beats_disk_mtime(tmp_path):
    state = FreeState(tmp_path / "s.json")
    state.label("L")["first_scan_done"] = True
    since = datetime(2024, 1, 1, tzinfo=timezone.utc)
    cutoff, why = resolve_cutoff(
        _spec(since=since),
        state,
        _Index(datetime(2026, 5, 24, tzinfo=timezone.utc)),
        False,
    )
    assert cutoff == since
    assert "configured since" in why


def test_no_local_files_means_no_cutoff(tmp_path):
    state = FreeState(tmp_path / "s.json")
    state.label("L")["first_scan_done"] = True
    cutoff, _ = resolve_cutoff(_spec(), state, _Index(None), False)
    assert cutoff is None


def test_future_recorded_cutoff_is_not_trusted(tmp_path):
    """State written before the pre-order fix: heal by examining everything once."""
    state = FreeState(tmp_path / "s.json")
    state.label("L")["first_scan_done"] = True
    state.label("L")["newest_release_seen"] = int(time.time()) + 40 * 86400
    cutoff, why = resolve_cutoff(_spec(), state, _Index(None), False)
    assert cutoff is None
    assert "in the future" in why


def test_preorder_does_not_hide_releases_that_come_out_before_it(tmp_path, monkeypatch):
    """Real A La Carte Records case: a pre-order dated 2027-02-05 set the cutoff, so the
    free sampler released on 2026-11-06 was skipped as already examined."""
    from bandcampsync import freesync

    now = datetime.now(timezone.utc)
    old = DiscoEntry(
        item_id=1, item_type="a", title="Old", release_date=now - timedelta(days=30)
    )
    sampler = DiscoEntry(
        item_id=2, item_type="a", title="Sampler", release_date=now - timedelta(days=1)
    )
    preorder = DiscoEntry(
        item_id=3,
        item_type="a",
        title="Preorder",
        release_date=now + timedelta(days=60),
    )
    disco = [preorder, old]
    monkeypatch.setattr(freesync, "list_discography", lambda api, band_id: disco)
    monkeypatch.setattr(
        freesync,
        "album_from_details",
        lambda details, label_name="": _album(item_id=details["id"], title="T"),
    )

    class _API:
        def tralbum_details(self, band_id, item_id, item_type):
            return {"id": item_id}

    state = FreeState(tmp_path / "s.json")
    spec = _spec(band_id=1)
    freesync.scan_label(_API(), spec, state, tmp_path)
    assert state.label("L")["newest_release_seen"] == int(old.release_date.timestamp())

    disco.insert(1, sampler)
    results, _index, _meta = freesync.scan_label(_API(), spec, state, tmp_path)
    assert 2 in {album.item_id for album, _status, _detail in results}


def test_only_preorders_records_no_cutoff(tmp_path, monkeypatch):
    from bandcampsync import freesync

    monkeypatch.setattr(freesync, "list_discography", lambda api, band_id: [])
    state = FreeState(tmp_path / "s.json")
    state.label("L")["newest_release_seen"] = int(time.time()) + 40 * 86400
    freesync.scan_label(object(), _spec(band_id=1), state, tmp_path)
    assert "newest_release_seen" not in state.label("L")


def _scan_behind_cutoff(tmp_path, monkeypatch, state, **spec_kwargs):
    """Scan a label whose only release is dated before the cutoff; return ids examined."""
    from bandcampsync import freesync

    now = datetime.now(timezone.utc)
    state.label("L")["first_scan_done"] = True
    state.label("L")["newest_release_seen"] = int((now - timedelta(days=5)).timestamp())
    entry = DiscoEntry(
        item_id=2, item_type="a", title="Comp", release_date=now - timedelta(days=60)
    )
    monkeypatch.setattr(freesync, "list_discography", lambda api, band_id: [entry])
    monkeypatch.setattr(
        freesync,
        "album_from_details",
        lambda details, label_name="": _album(item_id=details["id"]),
    )
    fetched = []

    class _API:
        def tralbum_details(self, band_id, item_id, item_type):
            fetched.append(item_id)
            return {"id": item_id}

    freesync.scan_label(_API(), _spec(band_id=1, **spec_kwargs), state, tmp_path)
    return fetched


def test_late_post_with_old_date_is_examined_once(tmp_path, monkeypatch):
    """A release posted after the scan but dated before the cutoff must not be missed."""
    state = FreeState(tmp_path / "s.json")
    assert _scan_behind_cutoff(tmp_path, monkeypatch, state) == [2]
    assert 2 in state.pending
    state.pending.clear()
    assert _scan_behind_cutoff(tmp_path, monkeypatch, state) == []


def test_retired_release_behind_cutoff_is_not_examined(tmp_path, monkeypatch):
    state = FreeState(tmp_path / "s.json")
    state.skipped[2] = "already owned"
    assert _scan_behind_cutoff(tmp_path, monkeypatch, state) == []


def test_configured_since_still_hides_unexamined_releases(tmp_path, monkeypatch):
    state = FreeState(tmp_path / "s.json")
    since = datetime.now(timezone.utc) - timedelta(days=10)
    assert _scan_behind_cutoff(tmp_path, monkeypatch, state, since=since) == []


# --- classification cache ---


def test_free_classification_cached_indefinitely(tmp_path):
    state = FreeState(tmp_path / "s.json")
    state.cache(_album(), is_free=True)
    state.items[42]["checked_ts"] = 0  # ancient
    assert state.cached(42) is not None


def test_paid_classification_expires_for_recheck(tmp_path):
    """Prices can change, so a not-free verdict must not be cached forever."""
    state = FreeState(tmp_path / "s.json")
    state.cache(_album(price=5.0), is_free=False)
    assert state.cached(42) is not None
    state.items[42]["checked_ts"] = time.time() - (RECHECK_DAYS + 1) * 86400
    assert state.cached(42) is None


def test_empty_release_rechecked_within_a_day(tmp_path):
    """A page with no tracks yet must not be pinned as not-free for a quarter.

    PRF publishes a month's tribute comp empty and adds tracks all month. Cached under
    RECHECK_DAYS it would stay invisible until long after it finished.
    """
    state = FreeState(tmp_path / "s.json")
    state.cache(_album(num_tracks=0), is_free=False)
    assert state.cached(42) is not None  # still fresh
    state.items[42]["checked_ts"] = time.time() - (EMPTY_RECHECK_HOURS + 1) * 3600
    assert state.cached(42) is None
    # ... and well inside the window a priced album would still be cached for.
    assert (EMPTY_RECHECK_HOURS + 1) * 3600 < RECHECK_DAYS * 86400


def test_priced_release_with_tracks_keeps_the_long_window(tmp_path):
    """The short window is only for empty pages, not for anything merely cheap."""
    state = FreeState(tmp_path / "s.json")
    state.cache(_album(price=5.0, num_tracks=12), is_free=False)
    state.items[42]["checked_ts"] = time.time() - (EMPTY_RECHECK_HOURS + 1) * 3600
    assert state.cached(42) is not None


def test_state_roundtrip(tmp_path):
    path = tmp_path / "s.json"
    state = FreeState(path)
    state.label("L")["band_id"] = 123
    state.cache(_album(), is_free=True)
    state.save()

    reloaded = FreeState(path)
    assert reloaded.labels["L"]["band_id"] == 123
    assert reloaded.cached(42)["title"].startswith("Atmospheric")


def test_state_survives_corrupt_file(tmp_path):
    path = tmp_path / "s.json"
    path.write_text("{not valid json", encoding="utf-8")
    state = FreeState(path)
    assert state.labels == {}
    assert state.items == {}


# --- local index ---


def test_index_matches_by_id_and_by_name(tmp_path):
    label_dir = tmp_path / "Future Avenue"
    with_id = (
        label_dir / "Various Artists - Atmospheric Progressive #020 (Free Download)"
    )
    with_id.mkdir(parents=True)
    (with_id / "bandcamp_item_id.txt").write_text("305708411\n")
    name_only = (
        label_dir / "Various Artists - Atmospheric Progressive #019 (Free Download)"
    )
    name_only.mkdir(parents=True)

    index = LabelIndex(tmp_path, "Future Avenue")
    assert 305708411 in index.ids

    by_id = _album(
        item_id=305708411, title="Atmospheric Progressive #020 (Free Download)"
    )
    assert index.find(by_id)[0] is not None

    by_name = _album(item_id=999, title="Atmospheric Progressive #019 (Free Download)")
    assert index.find(by_name)[0] == name_only.name

    missing = _album(item_id=1, title="Atmospheric Progressive #021 (Free Download)")
    assert index.find(missing)[0] is None


def test_index_normalisation_tolerates_punctuation_drift(tmp_path):
    """On-disk names come from zip filenames and drift from the remote title."""
    label_dir = tmp_path / "Future Avenue"
    (
        label_dir / "Various Artists - Best Of 2023 - The Originals (Free Download)"
    ).mkdir(parents=True)
    index = LabelIndex(tmp_path, "Future Avenue")
    remote = _album(item_id=7, title="Best Of 2023 | The Originals (Free Download)")
    assert index.find(remote)[0] is not None


def test_index_handles_missing_label_dir(tmp_path):
    index = LabelIndex(tmp_path, "Nonexistent Label")
    assert index.ids == set()
    assert index.newest_mtime() is None
    assert index.find(_album())[0] is None


# --- repair: extract only what is missing ---


def test_extract_missing_adds_only_absent_files(tmp_path):
    import zipfile
    from bandcampsync.freedownload import extract_missing

    local = tmp_path / "album"
    local.mkdir()
    (local / "01 One.flac").write_text("original one")
    (local / "02 Two.flac").write_text("original two")

    archive = tmp_path / "album.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("01 One.flac", "REPLACED")
        zf.writestr("02 Two.flac", "REPLACED")
        zf.writestr("03 Three.flac", "the missing track")
        zf.writestr("cover.jpg", "art")

    added = extract_missing(archive, local)

    assert sorted(added) == ["03 Three.flac", "cover.jpg"]
    # Existing files must not be rewritten.
    assert (local / "01 One.flac").read_text() == "original one"
    assert (local / "02 Two.flac").read_text() == "original two"
    assert (local / "03 Three.flac").read_text() == "the missing track"


def test_extract_missing_flattens_nested_entries(tmp_path):
    import zipfile
    from bandcampsync.freedownload import extract_missing

    local = tmp_path / "album"
    local.mkdir()
    archive = tmp_path / "album.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("nested/dir/04 Four.flac", "data")

    added = extract_missing(archive, local)
    assert added == ["04 Four.flac"]
    assert (local / "04 Four.flac").is_file()


def test_extract_missing_noop_when_complete(tmp_path):
    import zipfile
    from bandcampsync.freedownload import extract_missing

    local = tmp_path / "album"
    local.mkdir()
    (local / "01 One.flac").write_text("x")
    archive = tmp_path / "album.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("01 One.flac", "y")

    assert extract_missing(archive, local) == []


def test_extract_missing_matches_across_album_rename(tmp_path):
    """The real Weedian failure: the label renamed 'Trip to Poland' to
    'Trip to Poland II', and the album title is embedded in every filename. Comparing
    full filenames matched nothing and duplicated the entire 119-track directory."""
    import zipfile
    from bandcampsync.freedownload import extract_missing

    local = tmp_path / "album"
    local.mkdir()
    for n, t in [
        ("01", "Tortuga - Esoteric Order"),
        ("02", "Weedpecker - Reality Fades"),
    ]:
        (local / f"WEEDIAN - Trip to Poland (+100 Bands) - {n} {t}.flac").write_text(
            "old"
        )

    archive = tmp_path / "album.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        for n, t in [
            ("01", "Tortuga - Esoteric Order"),
            ("02", "Weedpecker - Reality Fades"),
            ("03", "Pemod - Meduza"),
        ]:
            zf.writestr(
                f"WEEDIAN - Trip to Poland II (+100 Bands) - {n} {t}.flac", "new"
            )

    added = extract_missing(archive, local)

    assert len(added) == 1
    assert "Pemod - Meduza" in added[0]
    assert len(list(local.glob("*.flac"))) == 3


def test_extract_missing_refuses_runaway_duplication(tmp_path):
    """Guard: if names have drifted beyond reconciliation, stop rather than double the
    directory."""
    import zipfile
    import pytest
    from bandcampsync.freedownload import AcquireError, extract_missing

    local = tmp_path / "album"
    local.mkdir()
    for i in range(10):
        (local / f"Completely Different Name {i:02d}.flac").write_text("x")

    archive = tmp_path / "album.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        for i in range(10):
            zf.writestr(f"Unrelated Naming Scheme {i:02d}.flac", "y")

    with pytest.raises(AcquireError, match="Refusing to duplicate"):
        extract_missing(archive, local, max_additions=2)


def test_pending_cleared_when_album_stops_being_free(tmp_path, monkeypatch):
    """A pending album that turns out not to be free must be dropped from pending,
    otherwise it bypasses the date cutoff and is reconsidered on every future run."""
    from bandcampsync import freesync
    from bandcampsync.labelconfig import LabelSpec
    from bandcampsync.labels import DiscoEntry

    state = freesync.FreeState(tmp_path / "s.json")
    state.label("L")["first_scan_done"] = True
    state.pending[7] = "L"

    entry = DiscoEntry(item_id=7, item_type="a", title="Streaming Only", artist="X")
    monkeypatch.setattr(freesync, "list_discography", lambda api, band_id: [entry])
    # price 0 but not downloadable -> not free
    monkeypatch.setattr(
        freesync,
        "album_from_details",
        lambda details, label_name="": FreeAlbum(
            item_id=7,
            title="Streaming Only",
            artist="X",
            url="",
            price=0.0,
            is_set_price=False,
            require_email=False,
            free_download=False,
            num_tracks=1,
            has_digital_download=False,
        ),
    )

    class _API:
        def tralbum_details(self, *a, **k):
            return {}

    spec = LabelSpec(name="L", url="https://l.bandcamp.com/", band_id=1)
    results, _index, _meta = freesync.scan_label(_API(), spec, state, tmp_path)

    assert results[0][1] == freesync.STATUS_NOT_FREE
    assert 7 not in state.pending


def test_pending_cleared_when_cached_not_free(tmp_path, monkeypatch):
    """Same, via the cached-classification shortcut rather than a fresh fetch."""
    from bandcampsync import freesync
    from bandcampsync.labelconfig import LabelSpec
    from bandcampsync.labels import DiscoEntry

    state = freesync.FreeState(tmp_path / "s.json")
    state.label("L")["first_scan_done"] = True
    state.pending[9] = "L"
    state.items[9] = {"title": "Paid", "is_free": False, "checked_ts": 2**31}

    entry = DiscoEntry(item_id=9, item_type="a", title="Paid", artist="X")
    monkeypatch.setattr(freesync, "list_discography", lambda api, band_id: [entry])

    spec = LabelSpec(name="L", url="https://l.bandcamp.com/", band_id=1)
    results, _index, _meta = freesync.scan_label(object(), spec, state, tmp_path)

    assert results[0][1] == freesync.STATUS_NOT_FREE
    assert 9 not in state.pending


# --- duplicate detection: report, never auto-merge ---


def _mkdirs(root, label, names):
    for n in names:
        (root / label / n).mkdir(parents=True)
    return root


def test_finds_catalogue_number_duplicates(tmp_path):
    """Real RDC Music case: the label added a catalogue number to the title."""
    from bandcampsync.freesync import find_duplicate_dirs

    _mkdirs(
        tmp_path, "RDC Music", ["Monzanto - Monzanto", "Monzanto - Monzanto -RDC 26"]
    )
    pairs = find_duplicate_dirs(tmp_path, "RDC Music")
    assert len(pairs) == 1


def test_finds_free_suffix_duplicates(tmp_path):
    """Real Projekt cases: '(free!)' and '(name-your-price)' suffixes."""
    from bandcampsync.freesync import find_duplicate_dirs

    _mkdirs(
        tmp_path,
        "Projekt Records",
        [
            "Various Artists - The Hues of Infinity",
            "Various Artists - The Hues of Infinity (free!)",
            "Various Projekt Artists - Projekt2022",
            "Various Projekt Artists - Projekt2022 (name-your-price)",
        ],
    )
    pairs = find_duplicate_dirs(tmp_path, "Projekt Records")
    assert len(pairs) == 2


def test_does_not_flag_sequels_as_duplicates(tmp_path):
    """Critical: Trip to Poland and Trip to Poland II are different albums. Merging
    them would lose music, so a trailing volume marker must never match."""
    from bandcampsync.freesync import find_duplicate_dirs

    _mkdirs(
        tmp_path,
        "Weedian",
        [
            "WEEDIAN - Trip to Poland",
            "WEEDIAN - Trip to Poland II (+100 Bands)",
            "WEEDIAN - Trip to Germany",
            "WEEDIAN - Trip to Germany II (+180 Bands)",
            "WEEDIAN - Volume I",
            "WEEDIAN - Volume II",
        ],
    )
    assert find_duplicate_dirs(tmp_path, "Weedian") == []


def test_does_not_flag_unrelated_titles(tmp_path):
    from bandcampsync.freesync import find_duplicate_dirs

    _mkdirs(
        tmp_path,
        "Future Avenue",
        [
            "Various Artists - Atmospheric Progressive #020 (Free Download)",
            "Various Artists - Atmospheric Progressive #021 (Free Download)",
        ],
    )
    assert find_duplicate_dirs(tmp_path, "Future Avenue") == []


def test_missing_label_dir_yields_no_pairs(tmp_path):
    from bandcampsync.freesync import find_duplicate_dirs

    assert find_duplicate_dirs(tmp_path, "Nonexistent") == []


def test_volume_suffix_is_not_a_catalogue_number(tmp_path):
    """'Album' vs 'Album vol 2' must not match, even though it shares the shape of a
    catalogue number like 'RDC 26'."""
    from bandcampsync.freesync import _looks_like_same_release

    assert _looks_like_same_release("some album", "some album vol 2") is False
    assert _looks_like_same_release("some album", "some album part 3") is False
    assert _looks_like_same_release("some album", "some album rdc 26") is True


def test_index_does_not_lose_directories_to_title_collisions(tmp_path):
    """The Audio Atelier has four distinct releases titled 'Best of 2025'. A dict keyed
    by title silently dropped all but one, so albums that were not on disk got reported
    as downloaded."""
    label_dir = tmp_path / "The Audio Atelier"
    (label_dir / "Noetic Resonance - Best Of 2025 (Free Download)").mkdir(parents=True)
    (label_dir / "Various Artist - Best of 2025 (Free Download)").mkdir(parents=True)

    index = LabelIndex(tmp_path, "The Audio Atelier")
    total = sum(len(v) for v in index.by_title.values())
    assert total == 2, "both directories must be indexed"

    album = _album(item_id=999, title="Best of 2025 (Free Download)")
    name, ambiguous = index.find(album)
    assert name is None
    assert ambiguous is True, "must not guess between same-titled directories"


def test_id_match_beats_title_collision(tmp_path):
    """Once id files exist the ambiguity is resolved."""
    label_dir = tmp_path / "L"
    a = label_dir / "Artist A - Best of 2025"
    b = label_dir / "Artist B - Best of 2025"
    a.mkdir(parents=True)
    b.mkdir(parents=True)
    (a / "bandcamp_item_id.txt").write_text("111\n")
    (b / "bandcamp_item_id.txt").write_text("222\n")

    index = LabelIndex(tmp_path, "L")
    assert index.find(_album(item_id=111, title="Best of 2025")) == (a.name, False)
    assert index.find(_album(item_id=222, title="Best of 2025")) == (b.name, False)
    # A third same-titled release is genuinely missing, not ambiguous: both local
    # directories are already claimed by other ids.
    assert index.find(_album(item_id=333, title="Best of 2025")) == (None, False)


def test_state_load_tolerates_malformed_keys(tmp_path):
    """A single bad key must not make the whole state file unreadable: that would reset
    every label to a first full scan and re-fetch thousands of albums."""
    import json

    path = tmp_path / "s.json"
    path.write_text(
        json.dumps(
            {
                "labels": {"L": {"band_id": 1}},
                "items": {"123": {"title": "ok"}, "None": {"title": ""}},
                "pending": {"456": "L", "junk": "L"},
            }
        ),
        encoding="utf-8",
    )
    state = FreeState(path)
    assert 123 in state.items
    assert state.items[123]["title"] == "ok"
    assert state.pending == {456: "L"}


def test_cache_refuses_album_without_item_id(tmp_path):
    """Storing under a None key is what corrupted the state file in the first place."""
    state = FreeState(tmp_path / "s.json")
    album = FreeAlbum(
        item_id=None,
        title="",
        artist="",
        url="",
        price=0.0,
        is_set_price=False,
        require_email=False,
        free_download=False,
        num_tracks=0,
    )
    state.cache(album, True)
    assert state.items == {}


def test_skipped_items_survive_state_roundtrip(tmp_path):
    """A release with no digital download can never succeed; recording it stops the
    tool retrying it on every run forever."""
    path = tmp_path / "s.json"
    state = FreeState(path)
    state.skipped[555] = "no flac download"
    state.pending[555] = "L"
    state.save()

    reloaded = FreeState(path)
    assert reloaded.skipped == {555: "no flac download"}


def test_scan_does_not_requeue_skipped_items(tmp_path, monkeypatch):
    from bandcampsync import freesync
    from bandcampsync.labelconfig import LabelSpec
    from bandcampsync.labels import DiscoEntry

    state = freesync.FreeState(tmp_path / "s.json")
    state.label("L")["first_scan_done"] = True
    state.skipped[7] = "no flac download"
    state.pending[7] = "L"

    entry = DiscoEntry(item_id=7, item_type="a", title="Tape Only", artist="X")
    monkeypatch.setattr(freesync, "list_discography", lambda api, band_id: [entry])
    monkeypatch.setattr(
        freesync,
        "album_from_details",
        lambda details, label_name="": FreeAlbum(
            item_id=7,
            title="Tape Only",
            artist="X",
            url="",
            price=0.0,
            is_set_price=False,
            require_email=False,
            free_download=False,
            num_tracks=5,
        ),
    )

    class _API:
        def tralbum_details(self, *a, **k):
            return {}

    spec = LabelSpec(name="L", url="https://l.bandcamp.com/", band_id=1)
    results, _index, _meta = freesync.scan_label(_API(), spec, state, tmp_path)

    assert results[0][1] == freesync.STATUS_ERROR
    assert "skipped" in results[0][2]
    assert 7 not in state.pending


def test_pending_albums_ignores_skipped(tmp_path):
    from bandcampsync import freesync
    from bandcampsync.labelconfig import FreeConfig, LabelSpec

    state = freesync.FreeState(tmp_path / "s.json")
    state.pending[1] = "L"
    state.pending[2] = "L"
    state.skipped[2] = "no flac download"
    state.items[1] = {"title": "ok", "url": "https://x.bandcamp.com/album/a"}
    state.items[2] = {"title": "tape", "url": "https://x.bandcamp.com/album/b"}

    config = FreeConfig(labels=[LabelSpec(name="L", url="https://l.bandcamp.com/")])
    out = freesync.pending_albums(config, state)
    assert [a.item_id for _lab, a in out] == [1]


def test_acquire_album_accepts_a_lazy_gmail_reader(monkeypatch):
    """The cached require_email flag is unreliable, so the reader is built on demand.
    acquire_album must therefore accept a callable, not just an instance."""
    from bandcampsync import freedownload
    from bandcampsync.labelconfig import FreeConfig, LabelSpec

    built = []

    class _Reader:
        def wait_for_link(self, item_id):
            return f"https://bandcamp.com/download?id={item_id}"

    def factory():
        built.append(1)
        return _Reader()

    # bandcamp emailed the link (returns None), so the reader must be constructed
    monkeypatch.setattr(freedownload, "request_download", lambda *a, **k: None)
    captured = {}
    monkeypatch.setattr(
        freedownload,
        "resolve_and_download",
        lambda url, album, label, media_dir, media_format="flac", temp_dir=None, stats=None: (
            captured.setdefault("url", url)
        ),
    )

    album = FreeAlbum(
        item_id=42,
        title="x",
        artist="a",
        url="",
        price=0.0,
        is_set_price=False,
        require_email=False,
        free_download=False,
        num_tracks=1,
    )
    config = FreeConfig(email="e@x.com", country="US", postcode="12345")
    spec = LabelSpec(name="L", url="https://l.bandcamp.com/")

    freedownload.acquire_album(album, spec, config, factory)
    assert built == [1], "reader should be built exactly once, on demand"
    assert "id=42" in captured["url"]


def test_acquire_album_still_accepts_a_plain_reader(monkeypatch):
    from bandcampsync import freedownload
    from bandcampsync.labelconfig import FreeConfig, LabelSpec

    class _Reader:
        def wait_for_link(self, item_id):
            return "https://bandcamp.com/download?id=7"

    monkeypatch.setattr(freedownload, "request_download", lambda *a, **k: None)
    monkeypatch.setattr(
        freedownload,
        "resolve_and_download",
        lambda *a, **k: "ok",
    )
    album = FreeAlbum(
        item_id=7,
        title="x",
        artist="a",
        url="",
        price=0.0,
        is_set_price=False,
        require_email=True,
        free_download=False,
        num_tracks=1,
    )
    config = FreeConfig(email="e@x.com", country="US", postcode="12345")
    spec = LabelSpec(name="L", url="https://l.bandcamp.com/")
    assert freedownload.acquire_album(album, spec, config, _Reader()) == "ok"


def test_download_loop_survives_a_transient_network_error(tmp_path, monkeypatch):
    """curl_cffi raises its own RequestException, which is not a ValueError. Letting it
    escape aborted a multi-hour batch after 50 successful downloads."""
    from bandcampsync import freesync
    from bandcampsync.labelconfig import FreeConfig, LabelSpec

    state_path = tmp_path / "s.json"
    state = freesync.FreeState(state_path)
    state.pending[1] = "L"
    state.pending[2] = "L"
    for i in (1, 2):
        state.items[i] = {
            "title": f"Album {i}",
            "url": f"https://x.bandcamp.com/album/{i}",
            "num_tracks": 3,
            "is_free": True,
        }
    state.save()

    media = tmp_path / "media"
    (media / "L").mkdir(parents=True)
    config = FreeConfig(
        labels=[LabelSpec(name="L", url="https://l.bandcamp.com/")],
        media_dir=media,
        email="e@x.com",
        country="US",
        postcode="12345",
    )

    class _Boom(Exception):
        """Stands in for curl_cffi.requests.exceptions.RequestException."""

    calls = []

    def fake_acquire(album, spec, cfg, gmail, temp_dir, stats=None):
        calls.append(album.item_id)
        if album.item_id == 1:
            raise _Boom("Resolving timed out after 30008 milliseconds")
        target = media / "L" / f"Album {album.item_id}"
        target.mkdir(parents=True, exist_ok=True)
        (target / "t.flac").write_text("x")
        return target

    monkeypatch.setattr("bandcampsync.freedownload.acquire_album", fake_acquire)

    done = freesync.do_free_sync(config, state_path, pending_only=True)

    # The failure must not stop the second album from being attempted.
    assert calls == [1, 2]
    assert sum(1 for _a, path, _e in done if path) == 1
    # A transient failure stays queued for the next run rather than being written off.
    assert 1 in freesync.FreeState(state_path).pending


def _sync_env(tmp_path, item_ids):
    from bandcampsync import freesync

    from bandcampsync.labelconfig import FreeConfig, LabelSpec

    state_path = tmp_path / "s.json"
    state = freesync.FreeState(state_path)
    for i in item_ids:
        state.pending[i] = "L"
        state.items[i] = {
            "title": f"Album {i}",
            "url": f"https://x.bandcamp.com/album/{i}",
            "num_tracks": 3,
            "is_free": True,
        }
    state.save()
    media = tmp_path / "media"
    (media / "L").mkdir(parents=True)
    config = FreeConfig(
        labels=[LabelSpec(name="L", url="https://l.bandcamp.com/")],
        media_dir=media,
        email="e@x.com",
        country="US",
        postcode="12345",
    )
    return config, state_path


def test_repeated_failures_eventually_give_up(tmp_path, monkeypatch):
    """An album priced at zero that bandcamp still refuses (an exhausted free-download
    allocation looks like this) would otherwise be retried on every run forever."""
    from bandcampsync import freesync

    config, state_path = _sync_env(tmp_path, [1])

    def always_fails(album, spec, cfg, gmail, temp_dir, stats=None):
        raise ValueError("Sorry, this item is no longer available for free.")

    monkeypatch.setattr("bandcampsync.freedownload.acquire_album", always_fails)

    for attempt in range(1, freesync.MAX_DOWNLOAD_ATTEMPTS + 1):
        freesync.do_free_sync(config, state_path, pending_only=True)
        state = freesync.FreeState(state_path)
        if attempt < freesync.MAX_DOWNLOAD_ATTEMPTS:
            assert 1 in state.pending, f"should still be queued after {attempt}"
            assert 1 not in state.skipped
    assert 1 not in state.pending
    assert 1 in state.skipped


def test_a_success_clears_the_failure_count(tmp_path, monkeypatch):
    from bandcampsync import freesync

    config, state_path = _sync_env(tmp_path, [2])
    calls = {"n": 0}

    def fails_once(album, spec, cfg, gmail, temp_dir, stats=None):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ValueError("transient")
        target = config.media_dir / "L" / "Album 2"
        target.mkdir(parents=True, exist_ok=True)
        (target / "t.flac").write_text("x")
        return target

    monkeypatch.setattr("bandcampsync.freedownload.acquire_album", fails_once)

    freesync.do_free_sync(config, state_path, pending_only=True)
    assert freesync.FreeState(state_path).failures.get(2) == 1
    freesync.do_free_sync(config, state_path, pending_only=True)
    state = freesync.FreeState(state_path)
    assert 2 not in state.failures
    assert 2 not in state.pending


# --- standalone tracks, not just albums ---


def test_request_download_names_the_item_type_correctly():
    """A free release can be a single track. Telling bandcamp "album" for a track makes
    it refuse with the same misleading "no longer available for free" message."""
    from bandcampsync.freedownload import _item_type_name

    def album(t):
        return FreeAlbum(
            item_id=1,
            title="x",
            artist="a",
            url="",
            price=0.0,
            is_set_price=False,
            require_email=False,
            free_download=False,
            num_tracks=1,
            item_type=t,
        )

    assert _item_type_name(album("a")) == "album"
    assert _item_type_name(album("t")) == "track"
    assert _item_type_name(album("track")) == "track"


def test_album_from_details_reads_the_item_type():
    from bandcampsync.labels import album_from_details

    assert album_from_details({"id": 1, "title": "x", "type": "t"}).item_type == "t"
    assert album_from_details({"id": 1, "title": "x", "type": "a"}).item_type == "a"
    # Absent means album, which is overwhelmingly the common case.
    assert album_from_details({"id": 1, "title": "x"}).item_type == "a"


def test_item_type_survives_the_state_cache(tmp_path):
    state = FreeState(tmp_path / "s.json")
    track = FreeAlbum(
        item_id=9,
        title="Rat Salad",
        artist="SECRET AGENT",
        url="u",
        price=0.0,
        is_set_price=False,
        require_email=False,
        free_download=False,
        num_tracks=1,
        item_type="t",
    )
    state.cache(track, True)
    state.save()
    assert FreeState(tmp_path / "s.json").items[9]["item_type"] == "t"


def test_track_target_path_is_built_from_metadata(tmp_path):
    """A track has no "Artist - Album.zip" filename to derive a directory from."""
    from bandcampsync.freedownload import _target_path

    track = FreeAlbum(
        item_id=9,
        title="Rat Salad",
        artist="SECRET AGENT",
        url="",
        price=0.0,
        is_set_price=False,
        require_email=False,
        free_download=False,
        num_tracks=1,
        item_type="t",
    )
    path = _target_path(tmp_path, "L", track, "Rat Salad.flac")
    assert path == tmp_path / "L" / "SECRET AGENT - Rat Salad"


def test_target_path_strips_path_separators_from_metadata(tmp_path):
    """The real VATERLAND case: a track whose artist contains "/" must not turn that into
    a directory separator. Windows rejects the resulting path outright, and on any OS it
    would silently nest the release one level too deep."""
    from bandcampsync.freedownload import _target_path

    track = FreeAlbum(
        item_id=2890937455,
        title="FTR-WEB 052: x-24-cx [Joy Division cover]",
        artist="Союз Дахау / Dachau Union",
        url="",
        price=0.0,
        is_set_price=False,
        require_email=False,
        free_download=False,
        num_tracks=1,
        item_type="t",
    )
    path = _target_path(tmp_path, "VATERLAND", track, None)
    assert path.parent == tmp_path / "VATERLAND"
    assert "/" not in path.name and "\\" not in path.name and ":" not in path.name


def test_target_path_cleans_zip_stem_and_label(tmp_path):
    """Album downloads take the zip-filename branch, which must be cleaned too - dedup
    matches local directories by name, so it has to agree with LocalMedia._clean_path."""
    from bandcampsync.freedownload import _target_path

    album = FreeAlbum(
        item_id=5,
        title="T",
        artist="A",
        url="",
        price=0.0,
        is_set_price=False,
        require_email=False,
        free_download=False,
        num_tracks=3,
        item_type="a",
    )
    path = _target_path(tmp_path, "L", album, "AC/DC - Vol: One.zip")
    assert path == tmp_path / "L" / "ACDC - Vol One"


def test_target_path_falls_back_to_item_id_when_name_cleans_to_empty(tmp_path):
    """A name made entirely of stripped characters must not yield the label directory."""
    from bandcampsync.freedownload import _target_path

    track = FreeAlbum(
        item_id=77,
        title="???",
        artist="///",
        url="",
        price=0.0,
        is_set_price=False,
        require_email=False,
        free_download=False,
        num_tracks=1,
        item_type="t",
    )
    path = _target_path(tmp_path, "L", track, None)
    assert path == tmp_path / "L" / "77"


def test_fetch_details_falls_back_to_track_type(monkeypatch):
    """The real SECRET AGENT Rat Salad case: the id only answers as a track. Querying it
    as an album returns an empty payload that mimics a delisted item."""
    from bandcampsync import freesync

    def fake_details(band_id, item_id, item_type):
        if item_type == "t":
            return {"id": item_id, "title": "Rat Salad", "type": "t", "price": 0.0}
        return {"id": None, "title": ""}  # empty as an album

    class _API:
        tralbum_details = staticmethod(fake_details)

    album = freesync._fetch_details_any_type(_API(), 1, 999, None, "L")
    assert album is not None
    assert album.item_id == 999
    assert album.item_type == "t"


def test_fetch_details_returns_none_when_truly_gone(monkeypatch):
    from bandcampsync import freesync

    class _API:
        @staticmethod
        def tralbum_details(band_id, item_id, item_type):
            return {"id": None, "title": ""}

    assert freesync._fetch_details_any_type(_API(), 1, 999, None, "L") is None


def test_unavailable_release_is_retryable_not_permanent(tmp_path, monkeypatch):
    """A release with an empty downloads dict is "currently unavailable" (Valentine
    Records pulled several while their listings stayed live). A label can re-enable it,
    so it must retry via the counter rather than being written off on the first failure
    like a genuinely FLAC-less cassette."""
    from bandcampsync import freesync

    config, state_path = _sync_env(tmp_path, [1])

    def unavailable(album, spec, cfg, gmail, temp_dir, stats=None):
        raise ValueError(
            "Release offers no downloads (id 1); it may be temporarily unavailable"
        )

    monkeypatch.setattr("bandcampsync.freedownload.acquire_album", unavailable)

    freesync.do_free_sync(config, state_path, pending_only=True)
    state = freesync.FreeState(state_path)
    assert 1 in state.pending, "an unavailable release must stay queued, not be skipped"
    assert 1 not in state.skipped
    assert state.failures.get(1) == 1


def test_missing_format_is_permanent(tmp_path, monkeypatch):
    """A release offering other formats but not FLAC (a cassette) will never gain it."""
    from bandcampsync import freesync

    config, state_path = _sync_env(tmp_path, [2])

    def no_flac(album, spec, cfg, gmail, temp_dir, stats=None):
        raise ValueError(
            "Download formats does not contain requested encoding: flac "
            "(available encodings: ['mp3-320', 'aac-hi'])"
        )

    monkeypatch.setattr("bandcampsync.freedownload.acquire_album", no_flac)

    freesync.do_free_sync(config, state_path, pending_only=True)
    state = freesync.FreeState(state_path)
    assert 2 not in state.pending
    assert 2 in state.skipped


def test_label_index_finds_albums_when_label_name_has_illegal_char(tmp_path):
    """The "What Do You Know About Ska Punk?" regression.

    The downloader strips the "?" when building the label directory, so the on-disk name
    has none. LabelIndex used the raw configured name, producing a path that cannot exist
    on Windows: it indexed nothing and reported every album as missing, queueing ~30 GB
    of albums that were already on disk.
    """
    label_dir = tmp_path / "What Do You Know About Ska Punk"
    (label_dir / "V-A - What Do You Know About Ska Punk- Vol. 1").mkdir(parents=True)

    index = LabelIndex(tmp_path, "What Do You Know About Ska Punk?")

    on_disk = _album(item_id=1, title="What Do You Know About Ska Punk? Vol. 1")
    assert index.find(on_disk)[0] is not None


def test_label_index_and_target_path_agree_on_label_dir(tmp_path):
    """The two derive the label directory independently; they must not diverge again."""
    from bandcampsync.freedownload import _target_path

    album = FreeAlbum(
        item_id=5,
        title="T",
        artist="A",
        url="",
        price=0.0,
        is_set_price=False,
        require_email=False,
        free_download=False,
        num_tracks=3,
        item_type="a",
    )
    for label_name in (
        "What Do You Know About Ska Punk?",
        "Don't Panic Records & Distro",
        "Memphis Concr\u00e8te",
        "Les Acteurs de L'Ombre Productions",
        "Facthedral's Hall",
        "\u30d4\u30f3\u30af\u30cd\u30aa\u30f3\u6771\u4eac",
    ):
        written = _target_path(tmp_path, label_name, album, "A - T.zip").parent
        looked_up = LabelIndex(tmp_path, label_name).dir
        assert written == looked_up, label_name


def test_label_dir_keeps_apostrophes_so_existing_directories_still_match(tmp_path):
    """Apostrophes are legal on disk and the existing library uses them. Stripping them
    (as clean_path_component does) would orphan every album already downloaded."""
    label_dir = tmp_path / "Don't Panic Records & Distro"
    (label_dir / "Various Artists - DeKalb Brawl City").mkdir(parents=True)

    index = LabelIndex(tmp_path, "Don't Panic Records & Distro")
    assert index.find(_album(item_id=2, title="DeKalb Brawl City"))[0] is not None


# --- watch_growth ---


def test_count_audio_files_counts_only_audio(tmp_path):
    from bandcampsync.freesync import count_audio_files

    d = tmp_path / "album"
    d.mkdir()
    for n in ("01.flac", "02.flac", "03.mp3"):
        (d / n).write_text("x")
    for n in ("cover.jpg", "notes.txt", "bandcamp_item_id.txt"):
        (d / n).write_text("x")

    assert count_audio_files(d) == 3


def test_count_audio_files_descends_one_level(tmp_path):
    from bandcampsync.freesync import count_audio_files

    d = tmp_path / "album"
    (d / "Disc 1").mkdir(parents=True)
    (d / "Disc 2").mkdir()
    for disc in ("Disc 1", "Disc 2"):
        for i in range(4):
            (d / disc / f"{i}.flac").write_text("x")

    assert count_audio_files(d) == 8


def test_count_audio_files_missing_directory_returns_none(tmp_path):
    from bandcampsync.freesync import count_audio_files

    assert count_audio_files(tmp_path / "nope") is None


# --- _write_id_file: never record a placeholder id (see LabelIndex._index) ---


def test_write_id_file_writes_integer_id(tmp_path):
    from bandcampsync.freedownload import _write_id_file

    written = _write_id_file(tmp_path, 883562875)

    assert written == tmp_path / "bandcamp_item_id.txt"
    assert written.read_text().strip() == "883562875"


def test_write_id_file_skips_none_id(tmp_path):
    from bandcampsync.freedownload import _write_id_file

    assert _write_id_file(tmp_path, None) is None
    # Nothing written at all: a file containing "None" reads as tracked but dedups
    # nothing, which is worse than falling back to title matching openly.
    assert not (tmp_path / "bandcamp_item_id.txt").exists()


def test_write_id_file_skips_non_numeric_id(tmp_path):
    from bandcampsync.freedownload import _write_id_file

    assert _write_id_file(tmp_path, "not-an-id") is None
    assert not (tmp_path / "bandcamp_item_id.txt").exists()


def test_write_id_file_no_overwrite_keeps_existing(tmp_path):
    from bandcampsync.freedownload import _write_id_file

    id_file = tmp_path / "bandcamp_item_id.txt"
    id_file.write_text("111\n")

    assert _write_id_file(tmp_path, 222, overwrite=False) is None
    assert id_file.read_text().strip() == "111"


def test_write_id_file_overwrites_by_default(tmp_path):
    from bandcampsync.freedownload import _write_id_file

    id_file = tmp_path / "bandcamp_item_id.txt"
    id_file.write_text("111\n")

    _write_id_file(tmp_path, 222)

    assert id_file.read_text().strip() == "222"


def test_label_index_ignores_placeholder_id_file(tmp_path):
    """The bug end to end: a "None" id file must not be treated as a tracked id."""
    from bandcampsync.freesync import LabelIndex

    album_dir = tmp_path / "Some Label" / "An Artist - An Album"
    album_dir.mkdir(parents=True)
    (album_dir / "bandcamp_item_id.txt").write_text("None\n")

    idx = LabelIndex(tmp_path, "Some Label")

    assert idx.ids == set()


# --- --max-gb accounting: charge each album for what IT downloaded ---


def test_download_budget_charges_reported_bytes_not_directory_size(
    tmp_path, monkeypatch
):
    """The 2026-08-22 regression: several releases merging into ONE directory made the
    budget count the whole accumulated folder once per album, so a run stopped at 12 of
    17 queued albums having moved about half of --max-gb."""
    from bandcampsync import freesync

    config, state_path = _sync_env(tmp_path, [1, 2, 3])
    shared = tmp_path / "media" / "L" / "Same Title"
    charged = []

    def fake_acquire(album, spec, cfg, gmail, temp_dir, stats=None):
        # Every album lands in the SAME directory and adds one 1 MB file to it, so the
        # directory grows 1 MB, 2 MB, 3 MB while each download is only ever 1 MB.
        shared.mkdir(parents=True, exist_ok=True)
        (shared / f"{album.item_id}.flac").write_bytes(b"x" * 1024 * 1024)
        if stats is not None:
            stats["bytes"] = 1024 * 1024
        charged.append(sum(p.stat().st_size for p in shared.rglob("*") if p.is_file()))
        return shared

    monkeypatch.setattr("bandcampsync.freedownload.acquire_album", fake_acquire)

    done = freesync.do_free_sync(
        config, state_path, pending_only=True, max_gb=2.5 / 1024
    )

    # Directory reached 3 MB, but each album only ever cost 1 MB. Charging directory
    # size would have spent 1+2 = 3 MB by the second album and stopped early.
    assert charged[-1] == 3 * 1024 * 1024, "all three should have been attempted"
    assert sum(1 for _a, p, _e in done if p) == 3
    assert freesync.FreeState(state_path).pending == {}


def test_download_budget_still_stops_when_genuinely_exceeded(tmp_path, monkeypatch):
    """The budget must still bite - the fix is about accuracy, not removing the cap."""
    from bandcampsync import freesync

    config, state_path = _sync_env(tmp_path, [1, 2, 3])
    attempted = []

    def fake_acquire(album, spec, cfg, gmail, temp_dir, stats=None):
        attempted.append(album.item_id)
        target = tmp_path / "media" / "L" / f"Album {album.item_id}"
        target.mkdir(parents=True, exist_ok=True)
        (target / "t.flac").write_text("x")
        if stats is not None:
            stats["bytes"] = 1024 * 1024  # 1 MB each
        return target

    monkeypatch.setattr("bandcampsync.freedownload.acquire_album", fake_acquire)

    # Budget of 1.5 MB: the first album fits, the second takes the running total past it,
    # and the loop breaks before the third.
    freesync.do_free_sync(config, state_path, pending_only=True, max_gb=1.5 / 1024)

    assert attempted == [1, 2], "should stop once the budget is spent"
    # Whatever did not go out stays queued for the next run.
    assert set(freesync.FreeState(state_path).pending) == {3}


def test_download_budget_falls_back_when_bytes_not_reported(tmp_path, monkeypatch):
    """A caller that does not fill stats still gets charged something, rather than
    nothing - which would let an unbounded run ignore --max-gb entirely."""
    from bandcampsync import freesync

    config, state_path = _sync_env(tmp_path, [1, 2])
    attempted = []

    def fake_acquire(album, spec, cfg, gmail, temp_dir, stats=None):
        attempted.append(album.item_id)
        target = tmp_path / "media" / "L" / f"Album {album.item_id}"
        target.mkdir(parents=True, exist_ok=True)
        (target / "t.flac").write_bytes(b"x" * 1024 * 1024)
        return target  # deliberately reports no stats

    monkeypatch.setattr("bandcampsync.freedownload.acquire_album", fake_acquire)

    freesync.do_free_sync(config, state_path, pending_only=True, max_gb=0.5 / 1024)

    assert attempted == [1], "the fallback measurement must still stop the run"


def test_resolve_and_download_reports_the_transferred_size(tmp_path, monkeypatch):
    """stats["bytes"] is the archive as downloaded, read before the single-track branch
    moves the temp file away."""
    from bandcampsync import freedownload

    payload = b"y" * 4096

    class _BC:
        def __init__(self, *a, **k):
            pass

        def get_download_file_url(self, item, encoding="flac"):
            return "https://example.com/x"

    def fake_download_file(url, fh):
        fh.write(payload)
        return "Artist - Album.flac"  # not a zip: exercises the move branch

    monkeypatch.setattr(freedownload, "Bandcamp", _BC)
    monkeypatch.setattr(freedownload, "download_file", fake_download_file)
    monkeypatch.setattr(freedownload, "stat_download", lambda bc, item, url: url)
    monkeypatch.setattr(freedownload, "is_zip_file", lambda p: False)

    album = FreeAlbum(
        item_id=7,
        title="Album",
        artist="Artist",
        url="",
        price=0.0,
        is_set_price=False,
        require_email=False,
        free_download=False,
        num_tracks=1,
    )
    stats = {}
    freedownload.resolve_and_download(
        "https://bandcamp.com/download?id=7",
        album,
        "L",
        tmp_path,
        temp_dir=str(tmp_path),
        stats=stats,
    )

    assert stats["bytes"] == len(payload)


# --- auto_repair: append-only top-ups of grown albums ---


def test_extract_missing_never_overwrites_an_existing_file(tmp_path):
    """A one-track directory has no shared prefix to strip while the archive does, so the
    keys disagree and the existing track looks 'missing'. It must not be written over."""
    import zipfile

    from bandcampsync.freedownload import extract_missing

    local = tmp_path / "album"
    local.mkdir()
    (local / "Comp - 01 One.flac").write_text("original")
    archive = tmp_path / "album.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("Comp - 01 One.flac", "REPLACED")
        zf.writestr("Comp - 02 Two.flac", "new")

    added = extract_missing(archive, local)

    assert added == ["Comp - 02 Two.flac"]
    assert (local / "Comp - 01 One.flac").read_text() == "original"


def test_extract_missing_append_only_refuses_when_a_local_track_is_gone(tmp_path):
    import zipfile

    import pytest

    from bandcampsync.freedownload import RepairRefused, extract_missing

    local = tmp_path / "album"
    local.mkdir()
    (local / "X - 01 Kept.flac").write_text("a")
    (local / "X - 02 Dropped.flac").write_text("b")
    archive = tmp_path / "album.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("X - 01 Kept.flac", "a")
        zf.writestr("X - 02 Replacement.flac", "c")
        zf.writestr("X - 03 New.flac", "d")

    with pytest.raises(RepairRefused, match="not in the current archive"):
        extract_missing(archive, local, append_only=True)
    # Nothing written, nothing removed.
    assert sorted(p.name for p in local.iterdir()) == [
        "X - 01 Kept.flac",
        "X - 02 Dropped.flac",
    ]


def test_extract_missing_append_only_allows_a_pure_append(tmp_path):
    import zipfile

    from bandcampsync.freedownload import extract_missing

    local = tmp_path / "album"
    local.mkdir()
    (local / "A - Comp - 01 One.flac").write_text("a")
    (local / "cover.png").write_text("art")
    (local / "bandcamp_item_id.txt").write_text("5")
    archive = tmp_path / "album.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("A - Comp - 01 One.flac", "a")
        zf.writestr("B - Comp - 02 Two.flac", "b")
        zf.writestr("cover.png", "art")

    assert extract_missing(archive, local, append_only=True) == [
        "B - Comp - 02 Two.flac"
    ]


def _zip(path, names):
    import zipfile

    with zipfile.ZipFile(path, "w") as zf:
        for name, data in names.items():
            zf.writestr(name, data)
    return path


def test_extract_missing_append_only_follows_a_renumber(tmp_path):
    """The real PRF November 2026 case: a track inserted at 06 pushed the closing track
    from 05 to 07 and moved 06 to 05. Same artists and titles, new numbers."""
    from bandcampsync.freedownload import extract_missing

    p = "November 2026- Fugazi"
    local = tmp_path / "album"
    local.mkdir()
    for name in [
        f"Danylo Mnych - {p} - 01 I'm So Tired.flac",
        f"Marc-O - {p} - 02 Burning.flac",
        f"I Am Wilbraham - {p} - 06 Promises.flac",
        f"Danylo Mnych - {p} - 05 Better Wings.flac",
    ]:
        (local / name).write_text("old")
    (local / "cover.png").write_text("art")
    archive = _zip(
        tmp_path / "a.zip",
        {
            f"Danylo Mnych - {p} - 01 I'm So Tired.flac": "old",
            f"Marc-O - {p} - 02 Burning.flac": "old",
            f"I Am Wilbraham - {p} - 05 Promises.flac": "new",
            f"hench - {p} - 06 long division.flac": "new",
            f"Danylo Mnych - {p} - 07 Better Wings.flac": "new",
            "cover.png": "art",
        },
    )

    added = extract_missing(archive, local, max_additions=1, append_only=True)

    assert added == [f"hench - {p} - 06 long division.flac"]
    assert sorted(p.name for p in local.iterdir()) == sorted(
        [
            f"Danylo Mnych - {p} - 01 I'm So Tired.flac",
            f"Marc-O - {p} - 02 Burning.flac",
            f"I Am Wilbraham - {p} - 05 Promises.flac",
            f"hench - {p} - 06 long division.flac",
            f"Danylo Mnych - {p} - 07 Better Wings.flac",
            "cover.png",
        ]
    )
    # The renumbered copies come from the archive, so their tags carry the new numbers.
    assert (local / f"Danylo Mnych - {p} - 07 Better Wings.flac").read_text() == "new"


def test_extract_missing_follows_an_insert_at_the_top(tmp_path):
    """Willowtip Sampler 2023: tracks inserted ahead of 01 renumber everything, which
    used to trip the runaway guard ("would add 44 files but only 10 were expected")."""
    from bandcampsync.freedownload import extract_missing

    local = tmp_path / "album"
    local.mkdir()
    for i in range(1, 6):
        (local / f"Band{i} - Sampler - {i:02d} Song{i}.flac").write_text("x")
    archive = _zip(
        tmp_path / "a.zip",
        {
            "New - Sampler - 01 Opener.flac": "n",
            **{
                f"Band{i} - Sampler - {i + 1:02d} Song{i}.flac": "x"
                for i in range(1, 6)
            },
        },
    )

    added = extract_missing(archive, local, max_additions=1, append_only=True)

    assert added == ["New - Sampler - 01 Opener.flac"]
    assert sorted(p.name for p in local.iterdir()) == sorted(
        ["New - Sampler - 01 Opener.flac"]
        + [f"Band{i} - Sampler - {i + 1:02d} Song{i}.flac" for i in range(1, 6)]
    )


def test_extract_missing_append_only_still_refuses_a_removal_beside_a_renumber(
    tmp_path,
):
    """Weedian's remove-plus-insert: one track renumbered, one gone. Nothing is touched."""
    import pytest

    from bandcampsync.freedownload import RepairRefused, extract_missing

    local = tmp_path / "album"
    local.mkdir()
    (local / "A - Trip - 01 Stays.flac").write_text("a")
    (local / "B - Trip - 02 Gone.flac").write_text("b")
    archive = _zip(
        tmp_path / "a.zip",
        {"C - Trip - 01 Inserted.flac": "c", "A - Trip - 02 Stays.flac": "a"},
    )

    with pytest.raises(RepairRefused, match="removed or renamed"):
        extract_missing(archive, local, append_only=True)
    assert sorted(p.name for p in local.iterdir()) == [
        "A - Trip - 01 Stays.flac",
        "B - Trip - 02 Gone.flac",
    ]


def test_extract_missing_does_not_guess_between_two_same_titled_tracks(tmp_path):
    """Two takes of one title: which local file became which number is unknowable."""
    import pytest

    from bandcampsync.freedownload import RepairRefused, extract_missing

    local = tmp_path / "album"
    local.mkdir()
    (local / "A - Comp - 01 Song.flac").write_text("1")
    (local / "A - Comp - 02 Song.flac").write_text("2")
    archive = _zip(
        tmp_path / "a.zip",
        {
            "N - Comp - 01 New.flac": "n",
            "A - Comp - 02 Song.flac": "2",
            "A - Comp - 03 Song.flac": "1",
        },
    )

    with pytest.raises(RepairRefused):
        extract_missing(archive, local, append_only=True)
    assert len(list(local.iterdir())) == 2


def test_strip_track_number_keeps_years_in_the_album_title():
    from bandcampsync.freedownload import _strip_track_number

    assert (
        _strip_track_number("Unwoman - 2026 Subscriber-Only Originals - 03 Song.flac")
        == "Unwoman - 2026 Subscriber-Only Originals - Song.flac"
    )
    assert _strip_track_number("07 Better Wings.flac") == "Better Wings.flac"
    assert _strip_track_number("cover.png") == "cover.png"


def test_auto_repair_requires_watch_growth():
    import pytest

    from bandcampsync.labelconfig import ConfigError, _validate_match

    with pytest.raises(ConfigError, match="without watch_growth"):
        _validate_match({"auto_repair": True}, "L")
    assert _validate_match({"auto_repair": True, "watch_growth": True}, "L")


def _growth_scan(tmp_path, monkeypatch, match, have=1, num_tracks=18, state=None):
    """Scan one label holding one downloaded album with `have` of `num_tracks` tracks."""
    from bandcampsync import freesync
    from bandcampsync.labels import DiscoEntry

    album_dir = tmp_path / "L" / "L - October"
    album_dir.mkdir(parents=True, exist_ok=True)
    (album_dir / "bandcamp_item_id.txt").write_text("7\n")
    for f in album_dir.glob("*.flac"):
        f.unlink()
    for i in range(have):
        (album_dir / f"{i:02d}.flac").write_text("x")

    state = state or freesync.FreeState(tmp_path / "s.json")
    entry = DiscoEntry(item_id=7, item_type="a", title="October", artist="L")
    monkeypatch.setattr(freesync, "list_discography", lambda api, band_id: [entry])
    monkeypatch.setattr(
        freesync,
        "album_from_details",
        lambda details, label_name="": _album(
            item_id=7, title="October", artist="L", num_tracks=num_tracks
        ),
    )

    class _API:
        def tralbum_details(self, *a, **k):
            return {}

    spec = LabelSpec(name="L", url="https://l.bandcamp.com/", band_id=1, match=match)
    results, _i, _m = freesync.scan_label(_API(), spec, state, tmp_path)
    return state, results[0]


def test_grown_on_auto_repair_label_is_queued(tmp_path, monkeypatch):
    from bandcampsync import freesync

    state, (_a, status, _d) = _growth_scan(
        tmp_path, monkeypatch, {"watch_growth": True, "auto_repair": True}
    )
    assert status == freesync.STATUS_REPAIRING
    assert state.repairs == {7: "L"}
    assert state.grown == {}


def test_grown_without_auto_repair_needs_attention(tmp_path, monkeypatch):
    from bandcampsync import freesync

    state, (_a, status, _d) = _growth_scan(
        tmp_path, monkeypatch, {"watch_growth": True}
    )
    assert status == freesync.STATUS_GROWN
    assert state.repairs == {}
    assert state.grown[7]["have"] == 1 and state.grown[7]["num_tracks"] == 18


def test_held_album_stays_held_until_track_count_changes(tmp_path, monkeypatch):
    from bandcampsync import freesync

    state = freesync.FreeState(tmp_path / "s.json")
    state.repair_held[7] = {"label": "L", "num_tracks": 18, "reason": "refused"}
    match = {"watch_growth": True, "auto_repair": True}

    state, (_a, status, detail) = _growth_scan(
        tmp_path, monkeypatch, match, state=state
    )
    assert status == freesync.STATUS_HELD
    assert "refused" in detail
    assert state.repairs == {}

    state, (_a, status, _d) = _growth_scan(
        tmp_path, monkeypatch, match, num_tracks=19, state=state
    )
    assert status == freesync.STATUS_REPAIRING
    assert 7 not in state.repair_held


def test_complete_album_clears_growth_bookkeeping(tmp_path, monkeypatch):
    from bandcampsync import freesync

    state = freesync.FreeState(tmp_path / "s.json")
    state.grown[7] = {"label": "L"}
    state.repair_held[7] = {"label": "L", "num_tracks": 3}
    state, (_a, status, _d) = _growth_scan(
        tmp_path, monkeypatch, {"watch_growth": True}, have=18, state=state
    )
    assert status == freesync.STATUS_DOWNLOADED
    assert state.grown == {} and state.repair_held == {}


def _repair_env(tmp_path, have=1, num_tracks=3):
    from bandcampsync import freesync
    from bandcampsync.labelconfig import FreeConfig

    media = tmp_path / "media"
    album_dir = media / "L" / "L - October"
    album_dir.mkdir(parents=True)
    (album_dir / "bandcamp_item_id.txt").write_text("7\n")
    for i in range(have):
        (album_dir / f"{i:02d}.flac").write_text("x")
    state = freesync.FreeState(tmp_path / "s.json")
    state.repairs[7] = "L"
    state.items[7] = {"title": "October", "num_tracks": num_tracks, "is_free": True}
    config = FreeConfig(
        labels=[
            LabelSpec(
                name="L",
                url="https://l.bandcamp.com/",
                match={"watch_growth": True, "auto_repair": True},
            )
        ],
        media_dir=media,
    )
    return config, state, album_dir


def test_drain_repairs_appends_and_records(tmp_path, monkeypatch):
    from bandcampsync import freesync

    config, state, _album_dir = _repair_env(tmp_path)

    def fake_repair(
        album, spec, cfg, path, gmail, temp_dir=None, append_only=False, stats=None
    ):
        assert append_only, "the sweep must only ever append"
        for i in (1, 2):
            (path / f"{i:02d}.flac").write_text("new")
        stats["bytes"] = 100
        return ["01.flac", "02.flac"]

    monkeypatch.setattr("bandcampsync.freedownload.repair_album", fake_repair)
    results, spent = freesync.drain_repairs(config, state, None)

    assert spent == 100
    assert results[0][1] == ["01.flac", "02.flac"]
    assert state.repairs == {} and state.repair_held == {}
    assert state.events[-1]["kind"] == "repaired"


def test_drain_repairs_holds_a_refused_repair(tmp_path, monkeypatch):
    from bandcampsync import freesync
    from bandcampsync.freedownload import RepairRefused

    config, state, album_dir = _repair_env(tmp_path)

    def refuse(*a, **k):
        raise RepairRefused("2 local track(s) are not in the current archive")

    monkeypatch.setattr("bandcampsync.freedownload.repair_album", refuse)
    freesync.drain_repairs(config, state, None)

    assert state.repairs == {}
    assert state.repair_held[7]["num_tracks"] == 3
    assert "not in the current archive" in state.repair_held[7]["reason"]
    assert state.events[-1]["kind"] == "held"
    assert len(list(album_dir.glob("*.flac"))) == 1


def test_drain_repairs_holds_when_archive_is_short(tmp_path, monkeypatch):
    """Weedian's Trip to Florida: the page lists a track twice, the archive holds it once.
    Without a hold the sweep would re-fetch the whole archive every day."""
    from bandcampsync import freesync

    config, state, _dir = _repair_env(tmp_path, have=1, num_tracks=3)

    def partial(
        album, spec, cfg, path, gmail, temp_dir=None, append_only=False, stats=None
    ):
        (path / "01.flac").write_text("new")
        return ["01.flac"]

    monkeypatch.setattr("bandcampsync.freedownload.repair_album", partial)
    freesync.drain_repairs(config, state, None)

    assert [e["kind"] for e in state.events] == ["repaired", "held"]
    assert "2 of the 3" in state.repair_held[7]["reason"]


def test_transient_repair_failure_stays_queued_then_holds(tmp_path, monkeypatch):
    from bandcampsync import freesync

    config, state, _dir = _repair_env(tmp_path)

    def boom(*a, **k):
        raise RuntimeError("curl (56)")

    monkeypatch.setattr("bandcampsync.freedownload.repair_album", boom)
    for _ in range(freesync.MAX_DOWNLOAD_ATTEMPTS - 1):
        freesync.drain_repairs(config, state, None)
        assert state.repairs == {7: "L"}
    freesync.drain_repairs(config, state, None)
    assert state.repairs == {}
    assert 7 in state.repair_held


def test_pending_only_run_drains_repairs_with_nothing_pending(tmp_path, monkeypatch):
    """The sweep calls --pending-only; an empty pending queue must not skip repairs."""
    from bandcampsync import freesync

    config, state, _dir = _repair_env(tmp_path)
    state.save()
    calls = []
    monkeypatch.setattr(
        "bandcampsync.freedownload.repair_album",
        lambda *a, **k: calls.append(1) or [],
    )
    freesync.do_free_sync(config, tmp_path / "s.json", pending_only=True)
    assert calls == [1]
    assert (tmp_path / "s.status.json").is_file()


def test_status_file_lists_grown_held_and_events(tmp_path):
    import json

    from bandcampsync import freesync

    state = freesync.FreeState(tmp_path / "state.json")
    state.grown[1] = {"label": "L", "title": "A", "have": 1, "num_tracks": 9, "ts": 5}
    state.hold(2, "L", _album(item_id=2, title="B", num_tracks=4), 3, "short")
    state.record("repaired", "L", _album(item_id=3, title="C"), "added 2")
    state.write_status()

    status = json.loads((tmp_path / "state.status.json").read_text("utf-8"))
    assert [g["item_id"] for g in status["grown"]] == [1]
    assert status["held"][0]["reason"] == "short"
    assert status["events"][0]["kind"] == "repaired"


def test_state_round_trips_growth_fields(tmp_path):
    from bandcampsync import freesync

    state = freesync.FreeState(tmp_path / "s.json")
    state.repairs[7] = "L"
    state.grown[8] = {"label": "L"}
    state.hold(9, "L", _album(item_id=9), 1, "r")
    state.record("held", "L", _album(item_id=9), "r")
    state.save()

    again = freesync.FreeState(tmp_path / "s.json")
    assert again.repairs == {7: "L"}
    assert 8 in again.grown and 9 in again.repair_held
    assert again.events[0]["item_id"] == 9


def test_prefilter_artist_regex():
    entry = DiscoEntry(item_id=1, item_type="a", title="X", artist="Label Compilation")
    assert prefilter(entry, {"artist_regex": "(?i)^label compilation$"})[0] is True
    assert prefilter(entry, {"artist_regex": "(?i)^various artists$"})[0] is False
    # An unknown credit falls through to the full check, as for various_artists.
    blank = DiscoEntry(item_id=1, item_type="a", title="X", artist="")
    assert prefilter(blank, {"artist_regex": "(?i)^various artists$"})[0] is True
