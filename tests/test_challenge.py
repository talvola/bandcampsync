"""Bandcamp's CDN bot check must stop a run, never be charged to an album or label."""

from types import SimpleNamespace

import pytest

from bandcampsync import freedownload, freesync
from bandcampsync.bandcamp import Bandcamp
from bandcampsync.challenge import ClientChallenge, is_client_challenge
from bandcampsync.download import download_file
from bandcampsync.labelconfig import LabelSpec
from bandcampsync.labels import BandcampAPI, FreeAlbum

PAGE = (
    "<!DOCTYPE html><html><head><title>Client Challenge</title>"
    '<link href="/_fs-ch-1T1wmsGaOgGaSxcX/assets/x.css"></head></html>'
)


class Response:
    status_code = 200
    headers = {"Content-Type": "text/html; charset=utf-8"}
    text = PAGE
    url = "https://x.bandcamp.com/"

    def close(self):
        pass


def respond(*a, **k):
    return Response()


def blocked(*a, **k):
    raise ClientChallenge("https://x.bandcamp.com/email_download")


def test_detects_only_the_challenge_page():
    assert is_client_challenge(PAGE)
    # An album by that name, and a real page that loads the CDN's script.
    assert not is_client_challenge("<title>Client Challenge | Some Band</title>")
    assert not is_client_challenge('<title>Band</title><script src="/_fs-ch-1/a.js">')
    assert not is_client_challenge(None)


def test_escapes_the_per_item_handlers():
    assert not issubclass(ClientChallenge, ValueError)


def test_collection_request():
    bc = Bandcamp("identity=x")
    bc.session = SimpleNamespace(request=respond)
    with pytest.raises(ClientChallenge):
        bc.verify_authentication()


def test_label_api():
    api = BandcampAPI(delay=0)
    api.session = SimpleNamespace(get=respond)
    with pytest.raises(ClientChallenge):
        api.band_details(1)


def test_email_download(monkeypatch):
    monkeypatch.setattr(freedownload.requests, "post", respond)
    with pytest.raises(ClientChallenge):
        freedownload.request_download(
            "https://x.bandcamp.com", _album(), "a@example.com", "US", "00000"
        )


def test_file_download(monkeypatch):
    monkeypatch.setattr("bandcampsync.download.requests.get", respond)
    with pytest.raises(ClientChallenge):
        download_file("https://x.bandcamp.com/f", None)


def _album():
    return FreeAlbum(
        item_id=7,
        title="T",
        artist="A",
        url="https://x.bandcamp.com/album/t",
        price=0.0,
        is_set_price=False,
        require_email=False,
        free_download=True,
        num_tracks=2,
    )


def _env(tmp_path, match=None):
    labels = [
        LabelSpec(name="L", url="https://x.bandcamp.com", match=match or {}),
        LabelSpec(name="M", url="https://y.bandcamp.com"),
    ]
    config = SimpleNamespace(
        labels=labels,
        enabled_labels=labels,
        media_dir=tmp_path / "media",
        request_delay=0,
    )
    (tmp_path / "media" / "L" / "A - T").mkdir(parents=True)
    state = freesync.FreeState(tmp_path / "state.json")
    state.cache(_album(), True)
    return config, state


def test_scan_aborts_at_the_first_blocked_label(tmp_path, monkeypatch):
    config, state = _env(tmp_path)
    scanned = []

    def scan(api, spec, *a):
        scanned.append(spec.name)
        blocked()

    monkeypatch.setattr(freesync, "scan_label", scan)
    with pytest.raises(ClientChallenge):
        freesync.generate_free_report(config, state.path)
    assert scanned == ["L"]
    assert state.status_path.exists()


def test_blocked_download_costs_no_strike(tmp_path, monkeypatch):
    config, state = _env(tmp_path)
    strikes = freesync.MAX_DOWNLOAD_ATTEMPTS - 1
    state.pending[7] = "L"
    state.failures[7] = strikes
    state.save()
    monkeypatch.setattr(freedownload, "acquire_album", blocked)
    with pytest.raises(ClientChallenge):
        freesync.do_free_sync(config, state.path, pending_only=True)
    after = freesync.FreeState(state.path)
    assert after.pending == {7: "L"}
    assert after.failures == {7: strikes}
    assert after.skipped == {}


def test_blocked_repair_costs_no_strike(tmp_path, monkeypatch):
    config, state = _env(tmp_path, {"watch_growth": True, "auto_repair": True})
    strikes = freesync.MAX_DOWNLOAD_ATTEMPTS - 1
    state.repairs[7] = "L"
    state.failures[7] = strikes
    monkeypatch.setattr(freedownload, "repair_album", blocked)
    with pytest.raises(ClientChallenge):
        freesync.drain_repairs(config, state, None)
    assert state.repairs == {7: "L"}
    assert state.failures == {7: strikes}
    assert state.repair_held == {}
