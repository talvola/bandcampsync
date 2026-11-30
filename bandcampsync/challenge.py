"""Recognise the bot-check page Bandcamp's CDN serves in place of real content.

It arrives as HTTP 200 text/html on every endpoint, the JSON ones included, so checking
the status code is not enough. This only detects the page: callers stop the run.
"""

import re

# EX_TEMPFAIL. Lets the scheduler scripts tell "blocked, try later" from a real failure.
EXIT_BLOCKED = 75

_TITLE_RE = re.compile(r"<title>\s*Client Challenge\s*</title>", re.IGNORECASE)


class ClientChallenge(Exception):
    """Bandcamp answered with a client challenge.

    Deliberately not a ValueError: BandcampError, LabelError and AcquireError all are, and
    every handler for those treats the failure as belonging to one album or label - retry
    it, count a strike, skip it. A challenge is site-wide, so it has to get past them.
    """

    def __init__(self, url):
        super().__init__(
            f"Bandcamp served a bot check (client challenge) instead of {url}. "
            f"Nothing is known to be wrong with the request itself; try again later."
        )


def is_client_challenge(body):
    # Both markers: an album could be titled "Client Challenge", and a genuine page may
    # load the CDN's script.
    return (
        isinstance(body, str)
        and "_fs-ch-" in body
        and _TITLE_RE.search(body) is not None
    )


def raise_if_challenged(body, url):
    if is_client_challenge(body):
        raise ClientChallenge(url)
