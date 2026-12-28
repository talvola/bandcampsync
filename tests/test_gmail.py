"""Tests for the Gmail download-link retrieval, using a fake session."""

import base64

import pytest

from bandcampsync import gmail
from bandcampsync.gmail import GmailError, GmailReader, _collect_text, _decode_part


def _b64(text):
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


def _message(item_id):
    body = (
        f"Hi there,\nTo start your free download please click:\n"
        f"https://bandcamp.com/download?from=email&amp;id={item_id}"
        f"&amp;payment_id=1&amp;sig=abc&amp;type=album\n"
    )
    return {"payload": {"body": {"data": _b64(body)}}}


class _FakeReader(GmailReader):
    """Bypasses the Google libraries; records how many message bodies were fetched."""

    def __init__(self, item_ids):
        self._ids = list(item_ids)
        self._message_links = {}
        self.fetched = 0

    def _get(self, url, **params):
        if url.endswith("/messages"):
            return {"messages": [{"id": str(i)} for i in self._ids]}
        self.fetched += 1
        return _message(int(url.rsplit("/", 1)[-1]))


def test_extracts_link_and_normalises_entities():
    reader = _FakeReader([111])
    links = reader.find_download_links()
    assert 111 in links
    assert "&amp;" not in links[111]
    assert "id=111" in links[111]


def test_short_circuits_on_wanted_item():
    """Gmail lists newest first and each body costs a request, so looking for a specific
    album must stop at the first match rather than reading every recent mail."""
    reader = _FakeReader([999, 888, 777, 666, 555])
    links = reader.find_download_links(want_item_id=999)
    assert 999 in links
    assert reader.fetched == 1


def test_reads_all_when_no_target_given():
    reader = _FakeReader([1, 2, 3])
    links = reader.find_download_links()
    assert set(links) == {1, 2, 3}
    assert reader.fetched == 3


def test_keeps_newest_when_item_repeats():
    reader = _FakeReader([42, 42])
    assert 42 in reader.find_download_links(want_item_id=42)
    assert reader.fetched == 1


def test_each_mail_is_read_once_across_checks():
    """A batch polls once per album; re-reading every mail each time exhausts the quota."""
    reader = _FakeReader([3, 2, 1])
    reader.find_download_links(want_item_id=99)
    assert reader.fetched == 3
    reader._ids.insert(0, 99)
    links = reader.find_download_links(want_item_id=99)
    assert 99 in links
    assert reader.fetched == 4
    assert set(reader.find_download_links()) == {99, 3, 2, 1}
    assert reader.fetched == 4


class _Response:
    def __init__(self, status_code, text=""):
        self.status_code = status_code
        self.text = text

    def json(self):
        return {"ok": True}


class _Session:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = 0

    def get(self, url, **kwargs):
        self.calls += 1
        return self.responses.pop(0)


def _reader_with(session):
    reader = _FakeReader([])
    reader.session = session
    return reader


QUOTA_403 = _Response(
    403,
    "Quota exceeded for quota metric 'Total Query Cost' and limit "
    "'Units per minute per user' of service 'gmail.googleapis.com'",
)
DAILY_403 = _Response(
    403, "Quota exceeded for quota metric 'Queries' and limit 'Queries per day'"
)
SCOPE_403 = _Response(403, "insufficient authentication scopes")


@pytest.mark.parametrize("limited", [QUOTA_403, _Response(429)])
def test_waits_out_the_per_minute_quota(mocker, limited):
    sleep = mocker.patch("bandcampsync.gmail.time.sleep")
    session = _Session(limited, _Response(200))
    assert GmailReader._get(_reader_with(session), "u") == {"ok": True}
    sleep.assert_called_once_with(gmail.QUOTA_WAIT)


def test_quota_retries_are_bounded(mocker):
    mocker.patch("bandcampsync.gmail.time.sleep")
    session = _Session(*[QUOTA_403] * 10)
    with pytest.raises(GmailError, match="403"):
        GmailReader._get(_reader_with(session), "u")
    assert session.calls == gmail.QUOTA_RETRIES + 1


@pytest.mark.parametrize("permanent", [DAILY_403, SCOPE_403])
def test_403_that_waiting_cannot_clear_fails_immediately(mocker, permanent):
    sleep = mocker.patch("bandcampsync.gmail.time.sleep")
    session = _Session(permanent)
    with pytest.raises(GmailError):
        GmailReader._get(_reader_with(session), "u")
    sleep.assert_not_called()


def test_collect_text_walks_nested_parts():
    payload = {
        "body": {},
        "parts": [
            {"body": {"data": _b64("plain part")}},
            {"parts": [{"body": {"data": _b64("nested part")}}], "body": {}},
        ],
    }
    text = _collect_text(payload)
    assert "plain part" in text
    assert "nested part" in text


def test_decode_part_handles_missing_padding_and_junk():
    assert _decode_part("") == ""
    assert _decode_part(None) == ""
    assert "hello" in _decode_part(_b64("hello"))
