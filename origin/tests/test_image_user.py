"""The API answers requests as a user that is not root (MIP-3828). CI builds no image, so these read
the start command; the pull request that added them ran the image itself."""

from __future__ import annotations

import re
from pathlib import Path

from django.test import SimpleTestCase

DOCKERFILE = (Path(__file__).resolve().parents[2] / "Dockerfile").read_text()
CMD = DOCKERFILE[DOCKERFILE.index("\nCMD [") :].replace("\\\n", " ").replace('\\"', '"')


class TestTheImageUser(SimpleTestCase):
    def test_gunicorn_runs_as_the_user_the_image_makes(self):
        user = re.search(r"^RUN useradd .* (\w+)$", DOCKERFILE, re.MULTILINE).group(1)
        self.assertRegex(
            CMD, rf"&& +exec setpriv --reuid={user} --regid={user} [^&;|]*--no-new-privs +gunicorn "
        )

    def test_uploads_and_the_model_key_are_handed_over_before_it_starts(self):
        before = CMD[: CMD.index("exec setpriv")]
        # Removed first: on a restart of the same container it is the user's, and root may not
        # write to it.
        self.assertRegex(before, r"rm -f (/tmp/gemini-sa\.json) && .*> \1 .*chown genos \1")
        # `-h`: a link inside the uploads never makes root change a file outside them.
        self.assertRegex(before, r'find "\$uploads" ! -user genos -exec chown -h genos:genos')
        self.assertLess(before.index("collectstatic"), before.index("chown -h"))
