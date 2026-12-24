"""Make the list of known scam links again (`services/content_filter/link_list.py`). For a developer's
machine: it downloads the sources, writes the two files into the source tree, and the change goes
through a pull request like any other. Nothing in production runs it.

    python manage.py refresh_scam_links                # download and write
    python manage.py refresh_scam_links --from DIR     # from files already downloaded

The sources and their licences are in `services/content_filter/data/NOTICE.md`. Nothing is written
when a download does not match its published checksum, or when the result looks wrong: far fewer or
far more entries than before, or a site on it that people link to every day.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
from datetime import datetime, timezone
from pathlib import Path

import requests
from django.core.management.base import BaseCommand, CommandError

from origin.services.content_filter import link_list

SOURCES = {
    "phishing-domains-ACTIVE.txt": "https://phish.co.za/latest/phishing-domains-ACTIVE.txt",
    "phishing-links-ACTIVE.txt": "https://phish.co.za/latest/phishing-links-ACTIVE.txt",
    "majestic_million.csv": "https://downloads.majestic.com/majestic_million.csv",
    "public_suffix_list.dat": "https://publicsuffix.org/list/public_suffix_list.dat",
}
CHECKSUMS = (
    "https://raw.githubusercontent.com/Phishing-Database/checksums/refs/heads/master/{}.sha256"
)
WELL_KNOWN = 100_000
# Never on the list, whatever the sources say.
EVERYDAY = (
    *("genosai.dev", "google.com", "docs.google.com", "drive.google.com", "github.com"),
    *("gitlab.com", "slack.com", "notion.so", "figma.com", "microsoft.com", "sharepoint.com"),
    *("firebasestorage.googleapis.com", "storage.googleapis.com", "storage.cloud.google.com"),
    *("forms.gle", "docs.googleusercontent.com", "s3.amazonaws.com", "blob.core.windows.net"),
    *("nyc3.digitaloceanspaces.com", "forms.zohopublic.com", "ap-south-1.linodeobjects.com"),
    *("ewr1.vultrobjects.com", "objectstorage.us-ashburn-1.oraclecloud.com", "typeform.com"),
    *("dropbox.com", "youtube.com", "zoom.us", "wikipedia.org", "amazonaws.com", "bit.ly"),
)
FEWEST, MOST = 100_000, 1_000_000


class Command(BaseCommand):
    help = "Download the scam link sources and write the packed list into the source tree."

    def add_arguments(self, parser):
        parser.add_argument("--from", dest="folder", type=Path, help="Read the sources from here.")
        parser.add_argument("--to", type=Path, default=link_list.DATA, help="Where to write.")

    def handle(self, *args, folder, to, **options):
        texts = {name: self._read(name, folder) for name in SOURCES}
        ranks = csv.DictReader(io.StringIO(texts["majestic_million.csv"]))
        well_known = {row["Domain"] for row, _ in zip(ranks, range(WELL_KNOWN))}
        suffix_rules = {
            line.strip()
            for line in texts["public_suffix_list.dat"].splitlines()
            if line.strip() and not line.startswith("//")
        }
        keys = link_list.select(
            texts["phishing-domains-ACTIVE.txt"].splitlines(),
            texts["phishing-links-ACTIVE.txt"].splitlines(),
            well_known,
            suffix_rules,
        )
        if not FEWEST <= len(keys) <= MOST:
            raise CommandError(f"{len(keys)} entries: not between {FEWEST} and {MOST}.")
        if wrong := [host for host in EVERYDAY if keys.intersection(link_list.keys_for(host, ""))]:
            raise CommandError(f"Everyday sites on the list: {', '.join(wrong)}")
        packed = link_list.pack(keys)
        about = {
            "made": datetime.now(timezone.utc).date().isoformat(),
            "source": "https://github.com/Phishing-Database/Phishing.Database",
            "entries": len(packed) // link_list.RECORD,
            "source_sha256": {
                name: hashlib.sha256(texts[name].encode()).hexdigest()
                for name in SOURCES
                if name.startswith("phishing-")
            },
        }
        (to / "scam_links.bin").write_bytes(packed)
        (to / "scam_links.json").write_text(json.dumps(about, indent=2) + "\n")
        self.stdout.write(f"{about['entries']} entries, {len(packed)} bytes")

    def _read(self, name: str, folder: Path | None) -> str:
        if folder is not None:
            return (folder / name).read_text(encoding="utf-8")
        raw = self._get(SOURCES[name])
        if name.startswith("phishing-"):
            published = self._get(CHECKSUMS.format(name)).split()[0].decode()
            if hashlib.sha256(raw).hexdigest() != published:
                raise CommandError(f"{name} does not match its published checksum. Try again.")
        return raw.decode("utf-8")

    @staticmethod
    def _get(url: str) -> bytes:
        response = requests.get(url, timeout=120)
        response.raise_for_status()
        return response.content
