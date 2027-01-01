"""
Scanning and reporting for free / pay-what-you-want label downloads.

Scan strategy, per label:

  * The first time a label is scanned there is no date cutoff, so the whole back catalogue
    is examined. This catches free albums missed during manual downloading.
  * Afterwards the cutoff is the newest release date already examined, recorded in state.
    An explicit "since" in the config overrides it, --full-scan bypasses it, and the
    newest local file time is used only as a fallback for a label adopted with existing
    files but no recorded scan.
  * Albums found wanted but not yet downloaded are kept pending and reconsidered on every
    run regardless of the cutoff, so nothing is lost to a --limit run or a failure.

Album classifications are cached by item_id so a label's back catalogue is only fetched
once. Prices can change, so entries that were not free are re-checked periodically.
"""

import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path

from .challenge import ClientChallenge
from .labelconfig import MAX_PRICE, matches, prefilter
from .labels import (
    BandcampAPI,
    FreeAlbum,
    LabelError,
    RateLimited,
    album_from_details,
    list_discography,
)
from .logger import get_logger
from .media import LocalMedia, clean_label_dir_name

log = get_logger("freesync")

ITEM_INDEX_FILENAME = "bandcamp_item_id.txt"
# Non-free albums are re-checked after this many days in case a price has changed.
RECHECK_DAYS = 90
# Non-free albums with no tracks at all are re-checked after this many hours instead. Sub-
# daily, so a nightly sweep always re-prices them. See FreeState.cached.
EMPTY_RECHECK_HOURS = 12
# Give up on an album after this many consecutive failed download attempts.
MAX_DOWNLOAD_ATTEMPTS = 3
# How long FreeState.events keeps outcomes for the morning report, and a hard cap.
EVENT_KEEP_DAYS = 14
EVENT_KEEP_MAX = 500

STATUS_DOWNLOADED = "downloaded"
STATUS_WANTED = "wanted"
STATUS_NOT_FREE = "not-free"
STATUS_FILTERED = "filtered"
STATUS_ERROR = "error"
# Title matches more than one local directory, so neither downloading nor skipping is
# safe. Resolved by writing bandcamp_item_id.txt files.
STATUS_AMBIGUOUS = "ambiguous"
# Downloaded, but the local directory holds fewer audio files than the label now lists
# tracks: a release that grew after it was fetched. On a label without auto_repair it is
# only reported - topping one up is `--repair ITEM_ID`, a deliberate manual step - and it
# stays in FreeState.grown, which the morning report lists as needing attention.
STATUS_GROWN = "grown"
# Grown, on an auto_repair label: queued in FreeState.repairs for the download phase,
# which appends the new tracks (see drain_repairs).
STATUS_REPAIRING = "repairing"
# Grown, but a repair was refused or came up short at this same track count, so it is not
# retried - every attempt re-fetches the whole archive. Released automatically when the
# label's track count changes. Set by drain_repairs or by hand with --hold.
STATUS_HELD = "held"
ALL_STATUSES = (
    STATUS_WANTED,
    STATUS_REPAIRING,
    STATUS_GROWN,
    STATUS_HELD,
    STATUS_DOWNLOADED,
    STATUS_AMBIGUOUS,
    STATUS_NOT_FREE,
    STATUS_FILTERED,
    STATUS_ERROR,
)

# Extensions counted as tracks when checking a watch_growth label for growth.
AUDIO_EXTENSIONS = {
    ".flac",
    ".mp3",
    ".m4a",
    ".aac",
    ".ogg",
    ".oga",
    ".opus",
    ".wav",
    ".aif",
    ".aiff",
    ".alac",
    ".wma",
}


def count_audio_files(path):
    """Count audio files in an album directory, descending one level for multi-disc sets.

    Returns None if the directory cannot be read, which callers treat as "do not guess".
    """
    try:
        count = 0
        for child in Path(path).iterdir():
            if child.is_file():
                if child.suffix.lower() in AUDIO_EXTENSIONS:
                    count += 1
            elif child.is_dir():
                try:
                    count += sum(
                        1
                        for f in child.iterdir()
                        if f.is_file() and f.suffix.lower() in AUDIO_EXTENSIONS
                    )
                except OSError:
                    continue
        return count
    except OSError:
        return None


class FreeState:
    """Persistent scan state and album classification cache."""

    def __init__(self, state_path):
        self.path = Path(state_path)
        self.labels = {}
        self.items = {}
        # Albums classified as wanted but not yet downloaded. These are always
        # reconsidered regardless of the date cutoff, otherwise an album that was found
        # but not fetched (a --limit run, a failed download, or simply an older release
        # spotted during the first full scan) would fall behind the cutoff on the next
        # run and never be seen again.
        self.pending = {}
        # Items that can never be downloaded in the configured format - a physical-only
        # release with no digital files, for instance. Without this they stay pending and
        # are retried on every run forever.
        self.skipped = {}
        # Consecutive download failures per item. Some albums are priced at zero but
        # bandcamp still refuses the download - a limited free-download allocation that
        # has been used up looks exactly like this. Those cannot be told apart from a
        # transient fault on a single attempt, so count attempts and give up eventually.
        self.failures = {}
        # watch_growth bookkeeping, all keyed by item id. repairs is the auto_repair queue
        # (id -> label), drained like pending. repair_held and grown hold dicts describing
        # the album; see STATUS_HELD / STATUS_GROWN.
        self.repairs = {}
        self.repair_held = {}
        self.grown = {}
        # Recent outcomes (downloaded / repaired / held / failed), newest last, for the
        # morning report. Pruned to EVENT_KEEP_DAYS.
        self.events = []
        self.load()

    def load(self):
        if not self.path.is_file():
            log.info(f"No existing state file, starting fresh: {self.path}")
            return
        try:
            with open(self.path, "rt", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as e:
            log.warning(f"Could not read state file {self.path}: {e}, starting fresh")
            return
        self.labels = data.get("labels") or {}
        # Keys are coerced defensively: a malformed entry must not make the whole state
        # file unreadable, which would silently reset every label to a first full scan.
        self.items = self._int_keyed(data.get("items"), "items")
        self.pending = self._int_keyed(data.get("pending"), "pending")
        self.skipped = self._int_keyed(data.get("skipped"), "skipped")
        self.failures = self._int_keyed(data.get("failures"), "failures")
        self.repairs = self._int_keyed(data.get("repairs"), "repairs")
        self.repair_held = self._int_keyed(data.get("repair_held"), "repair_held")
        self.grown = self._int_keyed(data.get("grown"), "grown")
        self.events = list(data.get("events") or [])
        log.info(
            f"Loaded state: {len(self.labels)} labels, {len(self.items)} cached albums, "
            f"{len(self.pending)} pending, {len(self.skipped)} skipped from {self.path}"
        )

    @staticmethod
    def _int_keyed(mapping, what):
        out = {}
        dropped = 0
        for key, value in (mapping or {}).items():
            try:
                out[int(key)] = value
            except (TypeError, ValueError):
                dropped += 1
        if dropped:
            log.warning(
                f"Dropped {dropped} malformed {what} key(s) from the state file"
            )
        return out

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        # Serialise in memory and write once: json.dump issues thousands of
        # small writes, each a round trip over an SSHFS mount (~30 s per save).
        with open(tmp, "wt", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {
                        "labels": self.labels,
                        "items": {str(k): v for k, v in self.items.items()},
                        "pending": {str(k): v for k, v in self.pending.items()},
                        "skipped": {str(k): v for k, v in self.skipped.items()},
                        "failures": {str(k): v for k, v in self.failures.items()},
                        "repairs": {str(k): v for k, v in self.repairs.items()},
                        "repair_held": {str(k): v for k, v in self.repair_held.items()},
                        "grown": {str(k): v for k, v in self.grown.items()},
                        "events": self.events,
                    },
                    indent=1,
                    sort_keys=True,
                )
            )
        tmp.replace(self.path)
        log.info(f"Wrote state to {self.path}")

    def record(self, kind, label, album, detail=""):
        """Append an outcome to the event log the morning report reads."""
        self.events.append(
            {
                "ts": int(time.time()),
                "kind": kind,
                "label": label,
                "item_id": getattr(album, "item_id", None),
                "title": getattr(album, "title", "") or "",
                "detail": detail,
            }
        )
        horizon = time.time() - EVENT_KEEP_DAYS * 86400
        self.events = [e for e in self.events if e.get("ts", 0) >= horizon][
            -EVENT_KEEP_MAX:
        ]

    def hold(self, item_id, label, album, have, reason):
        """Stop auto-repairing an album at its current track count, and say why."""
        self.repairs.pop(item_id, None)
        self.grown.pop(item_id, None)
        self.repair_held[item_id] = {
            "label": label,
            "title": getattr(album, "title", "") or "",
            "num_tracks": getattr(album, "num_tracks", 0),
            "have": have,
            "reason": reason,
            "ts": int(time.time()),
        }

    @property
    def status_path(self):
        return self.path.with_name(self.path.stem + ".status.json")

    def write_status(self):
        """Write the small summary the morning report reads (C:\\projects\\morning-report).

        Separate from state.json - which is megabytes of classification cache - so that
        consumer depends on a short, stable shape rather than on scan internals. Written
        at the end of each run, not on every save().
        """

        def rows(mapping):
            return [
                {"item_id": k, **v}
                for k, v in sorted(mapping.items(), key=lambda kv: kv[1].get("ts", 0))
            ]

        status = {
            "generated": datetime.now().isoformat(timespec="seconds"),
            # Growth on a label without auto_repair: always needs a human.
            "grown": rows(self.grown),
            # Repairs refused or incomplete; the event log says when each happened.
            "held": rows(self.repair_held),
            "pending": len(self.pending),
            "repairs_queued": len(self.repairs),
            "events": self.events,
        }
        tmp = self.status_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(status, indent=1, ensure_ascii=False), "utf-8")
        tmp.replace(self.status_path)

    def label(self, name):
        return self.labels.setdefault(name, {})

    def has_scanned(self, name):
        return bool(self.labels.get(name, {}).get("first_scan_done"))

    def cached(self, item_id):
        """Return a cached classification, or None if absent or due for re-check."""
        entry = self.items.get(item_id)
        if not entry:
            return None
        if entry.get("is_free"):
            return entry
        age = time.time() - entry.get("checked_ts", 0)
        if not entry.get("num_tracks"):
            # Not free *and* no tracks is not a pricing verdict, it is an empty page.
            # Some of those never fill (physical-only listings), but some are releases
            # published ahead of their content: PRF posts a month's tribute comp empty
            # and adds tracks all month. Holding a not-free verdict for RECHECK_DAYS
            # would hide such a release for a whole quarter - long after it finished -
            # and neither the cutoff nor watch_growth would save it, because both act
            # on releases that got past this cache. Re-check sub-daily instead; there
            # are few enough empty pages corpus-wide for the extra requests not to
            # matter, and most sit behind a cutoff and are never fetched at all.
            return None if age > EMPTY_RECHECK_HOURS * 3600 else entry
        if age > RECHECK_DAYS * 86400:
            return None
        return entry

    def cache(self, album, is_free):
        if album.item_id is None:
            # A details response without an id is unusable: it cannot be correlated to a
            # download, and storing it under a None key corrupts the state file.
            log.warning(f"Refusing to cache an album with no item id: {album.title!r}")
            return
        self.items[album.item_id] = {
            "title": album.title,
            "artist": album.artist,
            "url": album.url,
            "price": album.price,
            "is_free": is_free,
            "require_email": album.require_email,
            "num_tracks": album.num_tracks,
            "item_type": album.item_type,
            "checked_ts": int(time.time()),
        }


class LabelIndex:
    """Index of what is already downloaded for one label.

    Scoped to the label's own directory rather than the whole media tree: it is much
    faster, and it avoids matching an album against a same-titled release by a different
    artist elsewhere in the collection.
    """

    def __init__(self, media_dir, label_name):
        # Must use the same derivation as freedownload._target_path, or this index looks
        # in a directory the downloader never writes to and every album reports as
        # missing. See clean_label_dir_name for the failure this prevents.
        self.dir = Path(media_dir) / clean_label_dir_name(label_name)
        self.by_id = {}
        # Titles are NOT unique: The Audio Atelier has four distinct releases all called
        # "Best of 2025 (Free Download)". Keyed by a plain dict, later directories would
        # overwrite earlier ones and every one of those releases would match whichever
        # survived - reporting albums as downloaded that are not on disk at all.
        self.by_title = {}
        self._index()

    @property
    def ids(self):
        return set(self.by_id)

    def _index(self):
        if not self.dir.is_dir():
            log.info(f"No local directory yet for label: {self.dir}")
            return
        for child in sorted(p for p in self.dir.iterdir() if p.is_dir()):
            id_file = child / ITEM_INDEX_FILENAME
            if id_file.is_file():
                try:
                    self.by_id[int(id_file.read_text().strip())] = child.name
                except (ValueError, OSError) as e:
                    log.warning(f"Could not read {id_file}: {e}")
            title = child.name.split(" - ", 1)[1] if " - " in child.name else child.name
            self.by_title.setdefault(LocalMedia._normalize_for_match(title), []).append(
                child.name
            )
        ambiguous = sum(1 for v in self.by_title.values() if len(v) > 1)
        log.info(
            f"Indexed {self.dir}: {len(self.by_id)} with ids, "
            f"{sum(len(v) for v in self.by_title.values())} directories"
            + (f", {ambiguous} title collision(s)" if ambiguous else "")
        )

    def find(self, album):
        """Locate an album locally.

        Returns (directory_name, ambiguous). An id match is authoritative. A title match
        is only trusted when exactly one directory carries that title; otherwise the
        result is ambiguous and the caller must not assume either way, because guessing
        wrong either re-downloads something already held or silently skips something
        missing. Writing bandcamp_item_id.txt files resolves it permanently.
        """
        if album.item_id in self.by_id:
            return self.by_id[album.item_id], False
        candidates = self.by_title.get(LocalMedia._normalize_for_match(album.title), [])
        # Directories already claimed by a different item id are not candidates.
        claimed = {name for iid, name in self.by_id.items() if iid != album.item_id}
        unclaimed = [c for c in candidates if c not in claimed]
        if len(unclaimed) == 1:
            return unclaimed[0], False
        if len(unclaimed) > 1:
            return None, True
        return None, False

    def newest_mtime(self):
        """Modification time of the newest file in the label directory, or None.

        Used as the default scan cutoff: it approximates when this label was last
        downloaded, so releases older than it are already accounted for.
        """
        if not self.dir.is_dir():
            return None
        newest = 0.0
        for path in self.dir.rglob("*"):
            try:
                mtime = path.stat().st_mtime
            except OSError:
                continue
            newest = max(newest, mtime)
        if not newest:
            return None
        return datetime.fromtimestamp(newest, tz=timezone.utc)


# Words a label may bolt onto a title without it being a different release. Catalogue
# numbers ("RDC 26") are matched separately by CATALOGUE_REGEX.
NOISE_TOKENS = {
    "free",
    "download",
    "downloads",
    "name",
    "your",
    "price",
    "nyp",
    "bonus",
    "digital",
    "edition",
    "remaster",
    "remastered",
}
# Whole phrases that survive normalisation as a single run of letters, because
# _normalize_for_match drops punctuation without inserting a space: "name-your-price"
# becomes "nameyourprice".
NOISE_PHRASES = {
    "free",
    "freedownload",
    "nameyourprice",
    "nyp",
    "bonus",
    "digital",
    "remaster",
    "remastered",
}
CATALOGUE_REGEX = re.compile(r"^([a-z]{2,6})\s*\d{1,4}$")
# Words that make a trailing number a volume marker rather than a catalogue number.
VOLUME_WORDS = {"vol", "volume", "pt", "part", "no", "chapter", "book", "series"}
# A trailing roman numeral or bare number usually marks a genuinely different volume
# (Trip to Poland vs Trip to Poland II), so those must never be called duplicates.
SEQUEL_REGEX = re.compile(r"^(i{1,3}|iv|v|vi{1,3}|ix|x{1,3}|\d{1,3})$")


def _looks_like_same_release(shorter, longer):
    """True when `longer` is `shorter` plus only decorative extra words.

    Deliberately conservative: a trailing volume marker means a genuinely different
    release, and treating those as duplicates would merge distinct albums and lose
    music. "Trip to Poland" and "Trip to Poland II" must never match.
    """
    if not shorter or not longer.startswith(shorter):
        return False
    remainder = longer[len(shorter) :].strip()
    if not remainder:
        return False

    # Catalogue numbers first: the digits in "rdc 26" would otherwise look like a sequel
    # number. Guard against "vol 2" and friends, which really are different releases.
    catalogue = CATALOGUE_REGEX.match(remainder)
    if catalogue and catalogue.group(1) not in VOLUME_WORDS:
        return True

    tokens = [t for t in remainder.split() if t]
    if not tokens:
        return False
    if any(SEQUEL_REGEX.match(t) for t in tokens):
        return False
    if remainder.replace(" ", "") in NOISE_PHRASES:
        return True
    return all(t in NOISE_TOKENS for t in tokens)


def find_duplicate_dirs(media_dir, label_name):
    """Return [(kept, candidate)] directory-name pairs that look like the same release.

    Labels rename releases after the fact - adding a catalogue number, dropping a
    "(free!)" suffix - which defeats exact title matching and leaves two copies on disk.
    This only reports; deciding which to remove is a judgement call.
    """
    label_dir = Path(media_dir) / label_name
    if not label_dir.is_dir():
        return []
    titles = {}
    for child in sorted(p for p in label_dir.iterdir() if p.is_dir()):
        title = child.name.split(" - ", 1)[1] if " - " in child.name else child.name
        titles[child.name] = LocalMedia._normalize_for_match(title)

    pairs = []
    names = list(titles)
    for i, a in enumerate(names):
        for b in names[i + 1 :]:
            na, nb = titles[a], titles[b]
            if na == nb:
                pairs.append((a, b))
            elif _looks_like_same_release(na, nb):
                pairs.append((a, b))
            elif _looks_like_same_release(nb, na):
                pairs.append((b, a))
    return pairs


def report_duplicates(config, only_labels=None, output=None):
    """Print likely duplicate directories for every configured label. Local only."""
    total = 0
    for spec in config.labels:
        if only_labels and spec.name not in only_labels:
            continue
        pairs = find_duplicate_dirs(config.media_dir, spec.name)
        if not pairs:
            continue
        _safe_print("", output)
        _safe_print(f"=== {spec.name} ===", output)
        for a, b in pairs:
            total += 1
            _safe_print("  possible duplicate:", output)
            _safe_print(f"    {a}", output)
            _safe_print(f"    {b}", output)
    _safe_print("", output)
    _safe_print(f"{total} possible duplicate pair(s) found", output)
    return total


def resolve_cutoff(spec, state, index, full_scan):
    """Decide the release-date cutoff for a label scan. Returns (cutoff, why).

    The cutoff is the newest *release date already examined*, recorded in state - not the
    newest local file time. Those differ, and using file time is actively wrong: it
    updates whenever anything is downloaded, so fetching a new release would push the
    cutoff past older releases that had not been fetched yet, hiding them permanently.
    File time is only a fallback for a label adopted with existing local files but no
    recorded scan.
    """
    if full_scan:
        return None, "full scan requested"
    if not state.has_scanned(spec.name):
        return None, "first scan of this label, examining the full back catalogue"
    if spec.match.get("watch_growth"):
        # A cutoff and watch_growth are contradictory: the cutoff exists to skip releases
        # already examined, which is exactly the set watch_growth needs to re-examine. A
        # release also stops being the newest long before it stops growing - PRF's August
        # comp is still filling up when September's is posted, and September moves the
        # cutoff past it - so growth would go unnoticed precisely when it matters.
        return None, "watch_growth: re-examining the full catalogue every scan"
    if spec.since:
        return spec.since, f"configured since: {spec.since:%Y-%m-%d}"
    seen = state.label(spec.name).get("newest_release_seen")
    if seen:
        cutoff = datetime.fromtimestamp(seen, tz=timezone.utc)
        if cutoff > datetime.now(timezone.utc):
            # Recorded before scan_label stopped counting pre-orders. Everything released
            # since then was skipped unexamined, so only a full pass can be trusted.
            return None, (
                f"recorded cutoff {cutoff:%Y-%m-%d} is in the future (a pre-order), "
                f"examining everything"
            )
        return cutoff, f"newest release already examined: {cutoff:%Y-%m-%d}"
    mtime = index.newest_mtime()
    if mtime:
        return mtime, f"newest local file: {mtime:%Y-%m-%d}"
    return None, "no local files to date from, examining everything"


def _classify_growth(state, spec, album, have, grown_now):
    """Decide what a grown album is: held, queued for auto-repair, or needing a human.

    Returns the (album, status, detail) result tuple and updates the state queues.
    """
    item_id = album.item_id
    detail = f"{have} local file(s), {album.num_tracks} tracks now listed"
    held = state.repair_held.get(item_id)
    if held and held.get("num_tracks") == album.num_tracks:
        # Already tried (or deliberately parked) at exactly this track count. Retrying
        # would re-fetch the whole archive daily for the same outcome.
        state.repairs.pop(item_id, None)
        state.grown.pop(item_id, None)
        return album, STATUS_HELD, f"{detail}; held: {held.get('reason', '')}"
    # Either never held, or the label has changed the release since: try again.
    state.repair_held.pop(item_id, None)
    if spec.match.get("auto_repair"):
        state.repairs[item_id] = spec.name
        state.grown.pop(item_id, None)
        return album, STATUS_REPAIRING, detail
    grown_now.add(item_id)
    entry = state.grown.setdefault(item_id, {"ts": int(time.time())})
    entry.update(
        label=spec.name, title=album.title, have=have, num_tracks=album.num_tracks
    )
    return album, STATUS_GROWN, detail


def scan_label(api, spec, state, media_dir, full_scan=False):
    """Scan one label.

    Returns (results, index, meta) where results is a list of
    (album_or_stub, status, detail) tuples and meta describes what the scan considered.
    """
    log.info(f'Scanning label "{spec.name}" ({spec.url})')
    index = LabelIndex(media_dir, spec.name)

    band_id = spec.band_id or state.label(spec.name).get("band_id")
    if not band_id:
        band_id = api.resolve_band_id(spec.url)
        log.info(f'Resolved band_id for "{spec.name}": {band_id}')
    state.label(spec.name)["band_id"] = band_id

    cutoff, why = resolve_cutoff(spec, state, index, full_scan)
    log.info(f'Cutoff for "{spec.name}": {why}')

    discography = list_discography(api, band_id)
    log.info(f'"{spec.name}" discography: {len(discography)} items')

    considered = []
    skipped_cutoff = skipped_prefilter = late = 0
    for entry in discography:
        if entry.item_id is None:
            continue
        # Pending albums are always reconsidered, however old, until downloaded.
        is_pending = entry.item_id in state.pending
        behind = cutoff and entry.release_date and entry.release_date < cutoff
        # A date alone does not prove a release was examined: labels post things late
        # under an older date. Once examined it is in state.items, so this costs one
        # request per late release, ever. A configured since: is a deliberate limit.
        examined = entry.item_id in state.items or entry.item_id in state.skipped
        if behind and not is_pending and (examined or spec.since):
            skipped_cutoff += 1
            continue
        # Reject on the cheap metadata before spending a per-album request.
        keep, _reason = prefilter(entry, spec.match)
        if not keep:
            skipped_prefilter += 1
            continue
        if behind and not is_pending:
            late += 1
        considered.append(entry)
    log.info(
        f'"{spec.name}": {len(considered)} of {len(discography)} items to fetch '
        f"({skipped_cutoff} before cutoff, {skipped_prefilter} rejected by prefilter, "
        f"{late} behind the cutoff but never examined)"
    )

    results = []
    errors = 0
    grown_now = set()
    for entry in considered:
        item_id, item_type, title = entry.item_id, entry.item_type, entry.title
        cached = state.cached(item_id)
        if cached is not None and not cached.get("is_free"):
            # Same reasoning as the freshly-classified not-free branch below: a pending
            # entry must not survive a not-free verdict, or it bypasses the cutoff and
            # is reconsidered forever.
            state.pending.pop(item_id, None)
            results.append(
                (_Stub(item_id, title, cached), STATUS_NOT_FREE, "cached: not free")
            )
            continue
        try:
            details = api.tralbum_details(band_id, item_id, item_type)
            album = album_from_details(details, label_name=spec.name)
        except RateLimited:
            # Abort rather than marking every remaining album as failed. State is not
            # marked scanned, so the next run resumes the full sweep.
            log.error(
                f'Rate limited while scanning "{spec.name}" after '
                f"{len(results)}/{len(considered)} albums. Increase request_delay "
                f"and re-run; already-classified albums are cached."
            )
            raise
        except LabelError as e:
            log.warning(f"Failed to fetch details for {item_id} ({title}): {e}")
            results.append((_Stub(item_id, title, {}), STATUS_ERROR, str(e)))
            errors += 1
            continue

        state.cache(album, album.is_free)

        if not album.is_free or album.price > MAX_PRICE:
            # Clear any pending entry: an album can stop being free (labels re-price
            # them) or turn out never to have been downloadable. Leaving it pending
            # would make it bypass the cutoff and be retried on every future run.
            state.pending.pop(album.item_id, None)
            results.append((album, STATUS_NOT_FREE, f"{album.price} {album.currency}"))
            continue
        if album.item_id in state.skipped:
            state.pending.pop(album.item_id, None)
            results.append(
                (album, STATUS_ERROR, f"skipped: {state.skipped[album.item_id]}")
            )
            continue
        local, ambiguous = index.find(album)
        if local:
            state.pending.pop(album.item_id, None)
            # A watch_growth label keeps adding tracks to a release after publishing it -
            # PRF posts a month's tribute comp with two tracks and finishes it six weeks
            # later. Nothing else would ever notice: the release date does not move, so
            # the cutoff hides it, and the directory exists, so this branch calls it done.
            if spec.match.get("watch_growth") and album.num_tracks:
                have = count_audio_files(index.dir / local)
                if have is not None and have < album.num_tracks:
                    results.append(
                        _classify_growth(state, spec, album, have, grown_now)
                    )
                    continue
            # Complete (or not watched): nothing about its growth is outstanding.
            state.repairs.pop(album.item_id, None)
            state.repair_held.pop(album.item_id, None)
            state.grown.pop(album.item_id, None)
            results.append((album, STATUS_DOWNLOADED, local))
            continue
        if ambiguous:
            state.pending.pop(album.item_id, None)
            results.append(
                (
                    album,
                    STATUS_AMBIGUOUS,
                    "title matches several local directories; write "
                    "bandcamp_item_id.txt files to disambiguate",
                )
            )
            continue
        wanted, reason = matches(album, spec.match)
        if wanted:
            state.pending[album.item_id] = spec.name
        else:
            state.pending.pop(album.item_id, None)
        results.append((album, STATUS_WANTED if wanted else STATUS_FILTERED, reason))

    state.label(spec.name)["last_scan_ts"] = int(time.time())
    # Only record the label as fully scanned when nothing failed. Otherwise the next run
    # would apply a cutoff and silently skip whatever was missed.
    if errors:
        log.warning(
            f'"{spec.name}" had {errors} failed lookups; not marking as fully scanned '
            f"so the next run re-examines the full catalogue"
        )
    else:
        # Forget growth this label no longer shows (delisted, or the directory moved
        # away); otherwise it would sit in the morning report's attention list forever.
        # Only on a clean scan, so a failed lookup cannot clear a real entry.
        for stale in [
            iid
            for iid, g in state.grown.items()
            if g.get("label") == spec.name and iid not in grown_now
        ]:
            state.grown.pop(stale, None)
        state.label(spec.name)["first_scan_done"] = True
        # Record how far we got, so the next run only examines newer releases. Only on a
        # clean scan: recording it after failures would skip whatever was missed.
        # Pre-orders do not count: one dated months ahead would hide every release that
        # comes out before it (50 of 466 labels were stuck this way on 2026-12-31).
        now = datetime.now(timezone.utc)
        newest = max(
            (
                e.release_date
                for e in discography
                if e.release_date and e.release_date <= now
            ),
            default=None,
        )
        if newest:
            state.label(spec.name)["newest_release_seen"] = int(newest.timestamp())
        else:
            state.label(spec.name).pop("newest_release_seen", None)
    meta = {
        "cutoff_reason": why,
        "total": len(discography),
        "fetched": len(considered),
        "skipped_cutoff": skipped_cutoff,
        "skipped_prefilter": skipped_prefilter,
    }
    return results, index, meta


class _Stub:
    """Minimal stand-in for a FreeAlbum when only cached or partial data is available."""

    def __init__(self, item_id, title, cached):
        self.item_id = item_id
        self.title = title
        self.artist = cached.get("artist", "")
        self.price = cached.get("price", 0.0)
        self.num_tracks = cached.get("num_tracks", 0)
        self.require_email = cached.get("require_email", False)
        self.currency = ""
        self.url = ""
        self.release_date = None


def _safe_print(text, output=None):
    """Print guarding against Windows console encoding errors on unicode metadata."""
    stream = output
    try:
        if stream:
            stream.write(text + "\n")
        else:
            print(text)
    except UnicodeEncodeError:
        cleaned = text.encode("ascii", errors="replace").decode("ascii")
        if stream:
            stream.write(cleaned + "\n")
        else:
            print(cleaned)


def print_report(all_results, output=None, meta=None):
    """Print a per-label summary and the list of wanted albums."""
    meta = meta or {}
    totals = dict.fromkeys(ALL_STATUSES, 0)
    for label_name, results in all_results.items():
        counts = dict.fromkeys(ALL_STATUSES, 0)
        for _album, status, _detail in results:
            counts[status] = counts.get(status, 0) + 1
            totals[status] = totals.get(status, 0) + 1
        _safe_print("", output)
        _safe_print(f"=== {label_name} ===", output)
        info = meta.get(label_name)
        if info:
            # Without this an incremental run prints all zeros, which reads as a failure
            # rather than "nothing new since last time".
            _safe_print(f"  cutoff: {info['cutoff_reason']}", output)
            _safe_print(
                f"  {info['total']} releases, {info['fetched']} examined "
                f"({info['skipped_cutoff']} older than cutoff, "
                f"{info['skipped_prefilter']} filtered on artist/title)",
                output,
            )
        summary = "  " + "  ".join(f"{k}={v}" for k, v in counts.items() if v)
        _safe_print(summary if summary.strip() else "  nothing new", output)
        for album, status, detail in results:
            if status == STATUS_AMBIGUOUS:
                _safe_print(f"  AMBIGUOUS {album.artist} - {album.title}", output)
                _safe_print(f"          {album.url}", output)
                _safe_print(f"          {detail}", output)
                continue
            if status == STATUS_GROWN:
                _safe_print(f"  GROWN {album.artist} - {album.title}", output)
                _safe_print(f"          {detail}", output)
                _safe_print(
                    f"          top up with: --repair {album.item_id}",
                    output,
                )
                continue
            if status == STATUS_REPAIRING:
                _safe_print(f"  REPAIRING {album.artist} - {album.title}", output)
                _safe_print(f"          {detail}; auto_repair queued", output)
                continue
            if status == STATUS_HELD:
                _safe_print(f"  HELD {album.artist} - {album.title}", output)
                _safe_print(f"          {detail}", output)
                continue
            if status != STATUS_WANTED:
                continue
            email = " [needs email]" if getattr(album, "require_email", False) else ""
            date = ""
            if getattr(album, "release_date", None):
                date = f" {album.release_date:%Y-%m-%d}"
            _safe_print(
                f"  WANTED{date} {album.artist} - {album.title} "
                f"({album.num_tracks} tracks){email}",
                output,
            )
            _safe_print(f"          {album.url}", output)
            _safe_print(f"          matched: {detail}", output)

    _safe_print("", output)
    _safe_print("=== totals ===", output)
    for status in ALL_STATUSES:
        _safe_print(f"  {status:<12} {totals.get(status, 0)}", output)
    return totals


def scan_all(config, state, full_scan=False, only_labels=None):
    """Scan every enabled label. Returns ({label_name: results}, {label_name: meta})."""
    api = BandcampAPI(delay=config.request_delay)
    all_results = {}
    all_meta = {}
    for spec in config.enabled_labels:
        if only_labels and spec.name not in only_labels:
            continue
        try:
            results, _index, meta = scan_label(
                api, spec, state, config.media_dir, full_scan
            )
            all_meta[spec.name] = meta
        except ClientChallenge:
            # Site-wide, so every remaining label would fail too. Raised rather than
            # returned so the CLI exits nonzero and the sweep writes no success stamp:
            # on 2026-11-30 a scan with 158 of 455 labels blocked counted as a success.
            log.error(f'Aborting scan at "{spec.name}": blocked by bandcamp.com')
            state.save()
            state.write_status()
            raise
        except RateLimited as e:
            # Persist whatever was classified before giving up, so a re-run resumes
            # cheaply rather than re-fetching everything.
            all_results[spec.name] = [(_Stub(0, "", {}), STATUS_ERROR, str(e))]
            state.save()
            log.error("Aborting scan: rate limited by bandcamp.com")
            break
        except LabelError as e:
            log.error(f'Failed to scan label "{spec.name}": {e}')
            all_results[spec.name] = [(_Stub(0, "", {}), STATUS_ERROR, str(e))]
            state.save()
            continue
        except Exception as e:
            # One label's unexpected failure must not discard every other label's work.
            log.exception(f'Unexpected error scanning label "{spec.name}": {e}')
            all_results[spec.name] = [(_Stub(0, "", {}), STATUS_ERROR, repr(e))]
            state.save()
            continue
        all_results[spec.name] = results
        # Save after every label, not just at the end: a full sweep is many minutes of
        # requests and a crash partway through should not throw away the whole run.
        state.save()
    state.save()
    return all_results, all_meta


def generate_free_report(config, state_path, full_scan=False, only_labels=None):
    """Scan all enabled labels and print a report. Makes no changes to the media tree."""
    if not config.media_dir:
        raise ValueError("No media_dir configured under defaults in the config file")
    state = FreeState(state_path)
    all_results, all_meta = scan_all(config, state, full_scan, only_labels)
    print_report(all_results, meta=all_meta)
    state.write_status()
    return all_results


def backfill_ids(config, state, only_labels=None, apply=False, output=None):
    """Write bandcamp_item_id.txt into local directories that lack one.

    Dedup falls back to matching normalised titles when no id file exists, and that is
    fragile in practice: labels rename releases, add catalogue numbers, drop "(free!)"
    suffixes, and reuse titles across different releases. Stamping the item id makes
    matching exact and permanent.

    Cheap: one band_details request per label, no per-album lookups. Only writes where
    the mapping is unambiguous in both directions - exactly one local directory and
    exactly one remote release share the title.
    """
    api = BandcampAPI(delay=config.request_delay)
    totals = {"written": 0, "have": 0, "ambiguous": 0, "unmatched": 0}

    for spec in config.labels:
        if only_labels and spec.name not in only_labels:
            continue
        index = LabelIndex(config.media_dir, spec.name)
        if not index.dir.is_dir():
            continue
        band_id = spec.band_id or state.label(spec.name).get("band_id")
        if not band_id:
            try:
                band_id = api.resolve_band_id(spec.url)
            except LabelError as e:
                _safe_print(f"  {spec.name}: cannot resolve band id: {e}", output)
                continue

        try:
            disco = list_discography(api, band_id)
        except LabelError as e:
            _safe_print(f"  {spec.name}: discography failed: {e}", output)
            continue

        remote = {}
        for entry in disco:
            remote.setdefault(LocalMedia._normalize_for_match(entry.title), []).append(
                entry
            )

        rows = []
        for key, dirs in sorted(index.by_title.items()):
            for dirname in dirs:
                path = index.dir / dirname
                if (path / ITEM_INDEX_FILENAME).is_file():
                    totals["have"] += 1
                    continue
                candidates = remote.get(key, [])
                if len(candidates) == 1 and len(dirs) == 1:
                    rows.append((dirname, candidates[0].item_id, candidates[0].title))
                elif len(candidates) > 1 or len(dirs) > 1:
                    totals["ambiguous"] += 1
                    rows.append(
                        (
                            dirname,
                            None,
                            f"ambiguous: {len(candidates)} remote / {len(dirs)} local",
                        )
                    )
                else:
                    totals["unmatched"] += 1

        writable = [r for r in rows if r[1] is not None]
        if not rows:
            continue
        _safe_print("", output)
        _safe_print(f"=== {spec.name} ===", output)
        for dirname, item_id, note in rows:
            if item_id is None:
                _safe_print(f"  SKIP  {dirname}  ({note})", output)
            else:
                _safe_print(
                    f"  {'WRITE' if apply else 'would'} {item_id:<12} {dirname}", output
                )
        if apply:
            for dirname, item_id, _note in writable:
                (index.dir / dirname / ITEM_INDEX_FILENAME).write_text(f"{item_id}\n")
                totals["written"] += 1
        else:
            totals["written"] += len(writable)

    _safe_print("", output)
    verb = "wrote" if apply else "would write"
    _safe_print(
        f"{verb} {totals['written']} id file(s); {totals['have']} already had one, "
        f"{totals['ambiguous']} ambiguous, {totals['unmatched']} not found remotely",
        output,
    )
    if not apply:
        _safe_print("(dry run - pass --apply to write)", output)
    return totals


def _fetch_details_any_type(api, band_id, item_id, hint, label_name):
    """Fetch tralbum_details, trying both item types before giving up.

    An id resolves under exactly one type - a standalone track only answers as "t", an
    album only as "a" - and querying the wrong one returns an empty payload that looks
    like a delisted item. So try the hinted type first, then the other, and only treat it
    as gone when neither yields details.
    """
    order = ["t", "a"] if hint in ("t", "track") else ["a", "t"]
    for item_type in order:
        try:
            album = album_from_details(
                api.tralbum_details(band_id, item_id, item_type),
                label_name=label_name,
            )
        except LabelError as e:
            log.warning(f"Details fetch for {item_id} as {item_type!r} failed: {e}")
            continue
        if album.item_id is not None and album.title:
            return album
    return None


def pending_albums(config, state, api=None):
    """Rebuild FreeAlbum objects for everything queued, without re-scanning.

    A bounded run (--limit / --max-gb) leaves work queued, and re-scanning every label
    just to download it again costs hundreds of API calls for no new information. The
    pending items were already classified and matched, so the cached metadata is enough.
    Anything cached before the cache stored URLs is re-fetched individually.
    """
    specs = {spec.name: spec for spec in config.labels}
    out = []
    for item_id, label_name in sorted(state.pending.items()):
        if item_id in state.skipped:
            continue
        spec = specs.get(label_name)
        if not spec:
            log.warning(
                f"Pending item {item_id} belongs to unconfigured label {label_name!r}"
            )
            continue
        cached = state.items.get(item_id) or {}
        url = cached.get("url")
        if not url:
            if api is None:
                api = BandcampAPI(delay=config.request_delay)
            band_id = spec.band_id or state.label(spec.name).get("band_id")
            log.info(f"Cache predates URL storage, fetching details for {item_id}")
            album = _fetch_details_any_type(
                api, band_id, item_id, cached.get("item_type"), label_name
            )
            if album is None or album.item_id is None or not album.title:
                # Delisted or otherwise gone. Record it so the queue drains instead of
                # carrying an item that can never be fetched.
                log.warning(
                    f"Pending item {item_id} returns no usable details; recording it "
                    f"as unavailable"
                )
                state.skipped[item_id] = "no details from bandcamp"
                state.pending.pop(item_id, None)
                continue
            state.cache(album, album.is_free)
        else:
            album = _album_from_cache(item_id, label_name, cached)
        out.append((label_name, album))
    return out


def _album_from_cache(item_id, label_name, cached):
    return FreeAlbum(
        item_id=item_id,
        title=cached.get("title") or "",
        artist=cached.get("artist") or "",
        url=cached.get("url") or "",
        price=cached.get("price") or 0.0,
        is_set_price=False,
        require_email=bool(cached.get("require_email")),
        free_download=False,
        num_tracks=int(cached.get("num_tracks") or 0),
        item_type=cached.get("item_type") or "a",
        label_name=label_name,
    )


def drain_repairs(config, state, get_gmail_reader, temp_dir=None, budget=None, spent=0):
    """Top up every album in state.repairs, appending tracks and nothing else.

    Unattended, so stricter than a manual --repair: extract_missing runs append_only, and
    every way this can go other than "the new tracks were added" ends in state.hold() with
    a reason and a "held" event, which the morning report surfaces. Held albums are not
    retried until the label's track count changes - each attempt costs a whole archive.

    Returns (results, spent) where results is a list of (album, added_or_None, error).
    """
    from .freedownload import RepairRefused, repair_album

    specs = {spec.name: spec for spec in config.labels}
    indexes = {}
    results = []
    for item_id, label_name in sorted(state.repairs.items()):
        if budget and spent >= budget:
            log.warning("Reached the download budget; remaining repairs stay queued")
            break
        spec = specs.get(label_name)
        if spec is None or not spec.match.get("auto_repair"):
            # auto_repair was switched off since the scan queued it.
            state.repairs.pop(item_id, None)
            continue
        album = _album_from_cache(item_id, label_name, state.items.get(item_id) or {})
        if label_name not in indexes:
            indexes[label_name] = LabelIndex(config.media_dir, label_name)
        index = indexes[label_name]
        local, ambiguous = index.find(album)
        if not local or ambiguous:
            reason = (
                "several local directories match; write bandcamp_item_id.txt files"
                if ambiguous
                else "local directory not found"
            )
            state.hold(item_id, label_name, album, None, reason)
            state.record("held", label_name, album, reason)
            state.save()
            results.append((album, None, reason))
            continue
        path = index.dir / local
        before = count_audio_files(path)
        stats = {}
        try:
            added = repair_album(
                album,
                spec,
                config,
                path,
                get_gmail_reader,
                temp_dir=temp_dir,
                append_only=True,
                stats=stats,
            )
        except ClientChallenge:
            # Says nothing about this album, so no strike towards holding it.
            state.save()
            state.write_status()
            raise
        except RepairRefused as e:
            log.warning(f'Auto-repair of "{album.title}" refused: {e}')
            spent += stats.get("bytes") or 0
            state.hold(item_id, label_name, album, before, str(e)[:300])
            state.record("held", label_name, album, str(e)[:300])
            state.save()
            results.append((album, None, str(e)))
            continue
        except Exception as e:
            # Transient (network, Gmail slow): stays queued, but not forever.
            attempts = state.failures.get(item_id, 0) + 1
            state.failures[item_id] = attempts
            log.error(
                f'Auto-repair of "{album.title}" failed (attempt {attempts}): {e}'
            )
            if attempts >= MAX_DOWNLOAD_ATTEMPTS:
                state.failures.pop(item_id, None)
                reason = f"repair failed {attempts} times: {str(e)[:200]}"
                state.hold(item_id, label_name, album, before, reason)
                state.record("held", label_name, album, reason)
            state.save()
            results.append((album, None, str(e)))
            continue

        spent += stats.get("bytes") or 0
        have = count_audio_files(path)
        state.repairs.pop(item_id, None)
        state.failures.pop(item_id, None)
        state.record(
            "repaired",
            label_name,
            album,
            f"added {len(added)} file(s); {have} of {album.num_tracks} tracks",
        )
        log.info(
            f'Auto-repaired "{album.title}": added {len(added)} file(s), now {have} '
            f"of {album.num_tracks} tracks"
        )
        if have is not None and have < album.num_tracks:
            # The archive itself is short of what the page lists (Weedian's Trip to
            # Florida lists one track twice). Re-fetching tomorrow would change nothing.
            reason = (
                f"archive holds {have} of the {album.num_tracks} tracks the page lists"
            )
            state.hold(item_id, label_name, album, have, reason)
            state.record("held", label_name, album, reason)
        state.save()
        results.append((album, added, None))
    return results, spent


def do_hold(state_path, item_id, reason, label=""):
    """Park a grown album at its current track count (silences GROWN / auto-repair).

    For a GROWN that is a known false positive rather than real growth. Released by the
    next scan that sees a different track count.
    """
    state = FreeState(state_path)
    cached = state.items.get(item_id)
    if not cached:
        raise ValueError(f"Item {item_id} is not in the scan state")
    grown = state.grown.get(item_id) or {}
    label = label or grown.get("label") or state.repairs.get(item_id) or ""
    album = _album_from_cache(item_id, label, cached)
    state.hold(item_id, label, album, grown.get("have"), reason)
    state.save()
    state.write_status()
    log.info(f'Held "{album.title}" at {album.num_tracks} tracks: {reason}')


def do_repair(
    config,
    state_path,
    item_id,
    client_secret=None,
    token_path=None,
    temp_dir=None,
    only_labels=None,
):
    """Re-fetch one album and add only the files missing from its local directory.

    For albums a label extended after the original download. Bandcamp does not serve
    individual tracks of a compilation, so the whole archive has to come down even for a
    single missing file, but nothing already present is rewritten.

    only_labels restricts the search for the owning label. Worth passing: an album that is
    not pending has to be located by listing discographies until one contains it, which is
    a request per label and runs in config order - ~11 minutes at the default delay for a
    label near the end of a 426-label file, before the download even starts.
    """
    from .freedownload import repair_album

    state = FreeState(state_path)
    if not state.items.get(item_id):
        raise ValueError(
            f"Item {item_id} is not in the scan state; run --report first so it is known"
        )

    specs = {spec.name: spec for spec in config.labels}
    api = BandcampAPI(delay=config.request_delay)
    label_name = state.pending.get(item_id)
    if only_labels:
        # An explicit label is authoritative: skip the search entirely when it names one.
        named = [n for n in only_labels if n in specs]
        if len(named) == 1:
            label_name = named[0]
    if not label_name:
        # Not pending (it counts as downloaded), so find which label lists it.
        candidates = config.labels
        if only_labels:
            candidates = [s for s in candidates if s.name in only_labels]
        for spec in candidates:
            band_id = spec.band_id or state.label(spec.name).get("band_id")
            if not band_id:
                continue
            if any(e.item_id == item_id for e in list_discography(api, band_id)):
                label_name = spec.name
                break
    if not label_name or label_name not in specs:
        raise ValueError(f"Could not find a configured label owning item {item_id}")

    spec = specs[label_name]
    band_id = spec.band_id or state.label(spec.name).get("band_id")
    album = album_from_details(
        api.tralbum_details(band_id, item_id, "a"), label_name=label_name
    )

    index = LabelIndex(config.media_dir, label_name)
    local_name, ambiguous = index.find(album)
    if ambiguous:
        raise ValueError(
            f"{album.title!r} matches several directories under {label_name}; "
            f"write bandcamp_item_id.txt files to disambiguate before repairing"
        )
    if not local_name:
        raise ValueError(
            f"No local directory found for {album.title!r} under {label_name}; "
            f"use a normal download run rather than --repair"
        )
    local_path = Path(config.media_dir) / label_name / local_name
    existing = len([p for p in local_path.iterdir() if p.is_file()])
    log.info(
        f"Repairing {album.title!r} at {local_path} "
        f"({existing} local files, {album.num_tracks} remote tracks)"
    )

    # Built lazily and never gated on album.require_email: whether a link comes by email is
    # decided by /email_download when the request is made, and the flag disagrees - every
    # PRF release reports require_email False and still answers with no direct URL. Same
    # lazy factory do_free_sync uses, so an OAuth prompt only happens if a link is needed.
    _gmail = {}

    def get_gmail_reader():
        if "reader" not in _gmail:
            from .gmail import GmailReader, load_credentials

            _gmail["reader"] = GmailReader(load_credentials(client_secret, token_path))
        return _gmail["reader"]

    added = repair_album(
        album, spec, config, local_path, get_gmail_reader, temp_dir=temp_dir
    )
    if added:
        log.info(f"Added {len(added)} file(s):")
        for name in added:
            log.info(f"  {name}")
    else:
        log.info("Nothing was missing; no files added")
    # A manual repair settles whatever the sweep had outstanding for this album.
    state.grown.pop(item_id, None)
    state.repairs.pop(item_id, None)
    state.repair_held.pop(item_id, None)
    state.record("repaired", label_name, album, f"manual: added {len(added)} file(s)")
    state.save()
    state.write_status()
    return added


def do_free_sync(
    config,
    state_path,
    full_scan=False,
    only_labels=None,
    limit=None,
    max_gb=None,
    temp_dir=None,
    client_secret=None,
    token_path=None,
    pending_only=False,
):
    """Scan, then download everything wanted. Returns a list of (album, path or error)."""
    from .freedownload import acquire_album

    if not config.media_dir:
        raise ValueError("No media_dir configured under defaults in the config file")
    state = FreeState(state_path)
    specs = {spec.name: spec for spec in config.labels}
    if pending_only:
        log.info("Downloading the queued backlog without re-scanning")
        wanted = pending_albums(config, state)
        if only_labels:
            wanted = [(lab, a) for lab, a in wanted if lab in only_labels]
    else:
        all_results, all_meta = scan_all(config, state, full_scan, only_labels)
        print_report(all_results, meta=all_meta)
        wanted = [
            (label_name, album)
            for label_name, results in all_results.items()
            for album, status, _detail in results
            if status == STATUS_WANTED
        ]
    if not wanted and not state.repairs:
        log.info("Nothing to download")
        state.write_status()
        return []
    if limit:
        if len(wanted) > limit:
            log.warning(
                f"{len(wanted)} albums wanted, limiting this run to {limit}; "
                f"re-run to fetch the rest"
            )
        wanted = wanted[:limit]

    # Built on first use rather than up front. The cached require_email flag is not a
    # reliable predictor - bandcamp emails the link for albums cached as not requiring
    # it - and deciding up front meant those downloads failed outright even though
    # credentials were available.
    _gmail = {}

    def get_gmail_reader():
        if "reader" not in _gmail:
            from .gmail import GmailReader, load_credentials

            log.info("Album needs an emailed link, authorising Gmail")
            _gmail["reader"] = GmailReader(load_credentials(client_secret, token_path))
        return _gmail["reader"]

    done, downloaded_bytes = [], 0
    budget = int(max_gb * 1024**3) if max_gb else None
    for label_name, album in wanted:
        if budget and downloaded_bytes >= budget:
            log.warning(
                f"Reached the {max_gb} GB budget for this run, stopping. "
                f"Re-run to continue."
            )
            break
        stats = {}
        try:
            path = acquire_album(
                album,
                specs[label_name],
                config,
                get_gmail_reader,
                temp_dir,
                stats=stats,
            )
        except ClientChallenge:
            # Says nothing about this album, so no strike: three would move it to
            # state.skipped for good.
            state.save()
            state.write_status()
            raise
        except Exception as e:
            # Deliberately broad. A transient network fault - curl_cffi raises its own
            # RequestException, which is not a ValueError - would otherwise abort a
            # multi-hour batch partway through. One album failing must never cost the
            # rest of the run; anything not classified as permanent stays pending and is
            # retried on the next run.
            message = str(e)
            # A release that offers other formats but not the requested one will never
            # gain it (a cassette has no FLAC), so that is permanent. A release that
            # offers no downloads at all is "currently unavailable" and a label can
            # re-enable it, so treat that as retryable via the failure counter instead.
            permanent = ("does not contain requested encoding" in message) or (
                "No download available" in message
            )
            log.error(f'Failed to download "{album.title}": {e}')
            attempts = state.failures.get(album.item_id, 0) + 1
            state.failures[album.item_id] = attempts
            if not permanent and attempts >= MAX_DOWNLOAD_ATTEMPTS:
                log.warning(
                    f'"{album.title}" has failed {attempts} times; giving up on it. '
                    f"Clear it from state.failures to retry."
                )
                permanent = True
                message = f"{message} (after {attempts} attempts)"
            if permanent:
                log.warning(f'Marking "{album.title}" as permanently skipped')
                state.skipped[album.item_id] = message[:200]
                state.pending.pop(album.item_id, None)
                state.failures.pop(album.item_id, None)
                state.record("failed", label_name, album, message[:200])
            # Save either way: the attempt count has to survive the run, or a repeatedly
            # failing album is retried forever because every run starts it back at one.
            state.save()
            done.append((album, None, message))
            continue
        # What this album actually cost, as reported by the downloader. Measuring
        # path instead counts everything ALREADY in that directory, so an album landing
        # somewhere non-empty is charged for its neighbours too. When several releases
        # merged into one directory that compounded: on 2026-08-22 a 150-file folder was
        # charged 35+55+75+110+150 file-loads, ~12.5 GB against 4.3 GB on disk, and the
        # run stopped at 12 of 17 queued albums having moved barely half the budget.
        size = stats.get("bytes")
        if size is None:
            # Only reached by a caller that does not report; keep the old estimate
            # rather than charging nothing and letting the budget run away.
            size = sum(p.stat().st_size for p in path.rglob("*") if p.is_file())
        downloaded_bytes += size
        state.pending.pop(album.item_id, None)
        state.failures.pop(album.item_id, None)
        state.record("downloaded", label_name, album, Path(path).name)
        state.save()
        done.append((album, path, None))
        log.info(f'Downloaded "{album.title}" -> {path} ({size / 1024**3:.2f} GB)')

    ok = sum(1 for _a, p, _e in done if p)
    log.info(
        f"Downloaded {ok}/{len(done)} albums, {downloaded_bytes / 1024**3:.2f} GB total"
    )

    # Grown albums on auto_repair labels, after new releases and within the same budget.
    if state.repairs and not (budget and downloaded_bytes >= budget):
        log.info(f"Auto-repairing {len(state.repairs)} grown album(s)")
        repaired, downloaded_bytes = drain_repairs(
            config,
            state,
            get_gmail_reader,
            temp_dir=temp_dir,
            budget=budget,
            spent=downloaded_bytes,
        )
        fixed = sum(1 for _a, added, _e in repaired if added is not None)
        log.info(f"Auto-repaired {fixed}/{len(repaired)} album(s)")
    state.write_status()
    return done
