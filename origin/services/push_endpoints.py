"""Which URLs are accepted as Web Push endpoints (MIP-2886).

`settings.WEBPUSH_ALLOWED_HOSTS` entries are one of:

* a host name (`fcm.googleapis.com`),
* `*.suffix`, any sub-domain of it,
* a whole origin (`http://localhost:9999`), for a local stand-in only.

The first two require https with no port and no user-info.
"""

import re
from urllib.parse import urlsplit

from django.conf import settings

_PLAIN_HOST = re.compile(r"[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.?")
# Characters that URL parsers disagree about.
_AMBIGUOUS = re.compile(r"[\x00-\x20\x7f\\]")


def is_allowed_push_endpoint(url) -> bool:
    if not isinstance(url, str) or _AMBIGUOUS.search(url):
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    origin = f"{parts.scheme}://{parts.netloc}".lower()
    host = parts.netloc.lower().removesuffix(".")
    plain = parts.scheme == "https" and bool(_PLAIN_HOST.fullmatch(parts.netloc))
    for entry in settings.WEBPUSH_ALLOWED_HOSTS:
        entry = entry.strip().lower()
        if "://" in entry:
            if origin == entry:
                return True
        elif not plain:
            continue
        elif entry.startswith("*."):
            if host.endswith(entry[1:]):
                return True
        elif host == entry:
            return True
    return False
