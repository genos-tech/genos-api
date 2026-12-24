"""The list of known scam links: its file, how a link is looked up, and how the file is made.

`data/scam_links.bin` is a sorted run of `RECORD`-byte digests, one per listed host (`evil.example`)
or address (`shared.example/evil`, scheme and `#` part dropped). A digest keeps the file small and
the addresses out of the repository; a wrong match is about one in 600 million lookups. A lookup is
a binary search in the bytes, so the list costs its own size in memory and nothing to load.

`data/scam_links.json` says where the file came from and when. `manage.py refresh_scam_links` makes
both; the sources and their licences are in `data/NOTICE.md`.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from collections.abc import Iterable, Iterator
from functools import lru_cache
from pathlib import Path
from urllib.parse import unquote

DATA = Path(__file__).parent / "data"
RECORD = 6
# A listed host with this many listed hosts under it is a hosting service, not one scam page: its
# pages are listed one by one, and the service itself is left out.
SHARED_HOST_CHILDREN = 20
# Of a longer host only the whole and its last labels are looked up. Hardly any listed host has more.
MOST_LABELS = 10

_IPV4 = re.compile(r"\d{1,3}(?:\.\d{1,3}){3}")
_HOST = re.compile(r"(?=.{4,253}\Z)(?:[a-z0-9_-]{1,63}\.)+(?:[a-z]{2,63}|xn--[a-z0-9-]{2,59})")
# A browser takes any number of slashes after the scheme, and drops what comes before it.
_SCHEME = re.compile(r"(?i)[\x00-\x20]*(?:https?:[/\\]*|[/\\]{2,})")
_NOT_WEB = re.compile(r"(?i)\s*(?:mailto|tel|sms|data|blob|javascript|file):")
_IGNORED = re.compile(r"[\t\r\n]")


def clean_host(raw: str) -> str | None:
    """The host as the list writes it (lower case, punycode, no `www.`, port or sign-in part), or
    None."""
    host = unquote(raw).rsplit("@", 1)[-1]
    host = re.sub(r"[\u3002\uff0e\uff61]", ".", host)
    host = re.sub(r":\d*\Z", "", host).strip(". ").lower()
    if len(host) > 253:
        return None
    if not host.isascii():
        if host.count(".") > 20:  # slow to convert, and none is listed
            return None
        try:
            host = host.encode("idna").decode("ascii").lower()
        except UnicodeError:
            return None
    if _IPV4.fullmatch(host):
        return host
    if _HOST.fullmatch(host.removeprefix("www.")):
        return host.removeprefix("www.")
    return host if _HOST.fullmatch(host) else None


def split_link(link: str) -> tuple[str, str] | None:
    """`(host, rest)` of a web address, with or without its scheme; `rest` is the path and the
    query, "" for a bare host. None when there is no web host in it."""
    if _NOT_WEB.match(link):
        return None
    link = _SCHEME.sub("", _IGNORED.sub("", link), count=1)
    raw_host = re.split(r"[/\\?# ]", link, maxsplit=1)[0]
    host = clean_host(raw_host)
    if host is None:
        return None
    rest = link[len(raw_host) :].split("#", 1)[0].replace("\\", "/")
    return host, unquote(rest).rstrip("/ ?")


def _digest(key: str) -> bytes:
    return hashlib.sha256(key.encode("utf-8", "surrogatepass")).digest()[:RECORD]


def keys_for(host: str, rest: str) -> Iterator[str]:
    """Everything the list may know a link by: its host and the hosts above it, then the address."""
    yield host
    if not _IPV4.fullmatch(host):
        labels = host.split(".")
        for start in range(max(1, len(labels) - MOST_LABELS), len(labels) - 1):
            yield ".".join(labels[start:])
    if rest:
        yield host + rest
        if "?" in rest:
            yield host + rest.split("?", 1)[0].rstrip("/")


@lru_cache(maxsize=1)
def _records() -> bytes:
    return (DATA / "scam_links.bin").read_bytes()


def _has(records: bytes, key: str) -> bool:
    wanted, low, high = _digest(key), 0, len(records) // RECORD
    while low < high:
        middle = (low + high) // 2
        found = records[middle * RECORD : (middle + 1) * RECORD]
        if found == wanted:
            return True
        if found < wanted:
            low = middle + 1
        else:
            high = middle
    return False


def is_listed(link: str) -> bool:
    parts = split_link(link)
    return parts is not None and any(_has(_records(), key) for key in keys_for(*parts))


def about() -> dict:
    """When the list was made, from what, and how many entries it has."""
    return json.loads((DATA / "scam_links.json").read_text())


# ── making the file ──────────────────────────────────────────────────────────────────────────────


def select(
    domains: Iterable[str], links: Iterable[str], well_known: set[str], suffix_rules: set[str]
) -> set[str]:
    """The keys to list. A host many people use for good things is never listed itself, only
    addresses on it. That is a host

    * that is well known, or is a public suffix (every name under it is somebody else's);
    * with many listed hosts under it: a hosting service;
    * of a well-known site that is not a hosting service: `forms.example.com` is one of its own.
    """

    def is_suffix(host: str) -> bool:
        return host in suffix_rules or (
            f"*.{host.partition('.')[2]}" in suffix_rules and f"!{host}" not in suffix_rules
        )

    def is_shared(host: str) -> bool:
        return host in well_known or is_suffix(host) or children[host] >= SHARED_HOST_CHILDREN

    def is_part_of_a_known_site(host: str) -> bool:
        return any(
            above in well_known and children[above] < SHARED_HOST_CHILDREN for above in _above(host)
        )

    hosts: set[str] = set()
    addresses: set[str] = set()
    for line in (*domains, *links):
        parts = split_link(line.strip())
        if parts is None:
            continue
        host, rest = parts
        if rest:
            addresses.add(host + rest)
        else:
            hosts.add(host)
    children: Counter[str] = Counter()
    for host in hosts:
        children.update(_above(host))
    kept = {host for host in hosts if not is_shared(host) and not is_part_of_a_known_site(host)}
    return kept | {
        address
        for address in addresses
        if not kept.intersection(keys_for(re.split(r"[/?]", address, maxsplit=1)[0], ""))
    }


def _above(host: str) -> list[str]:
    return list(keys_for(host, ""))[1:]


def pack(keys: Iterable[str]) -> bytes:
    return b"".join(sorted({_digest(key) for key in keys}))
