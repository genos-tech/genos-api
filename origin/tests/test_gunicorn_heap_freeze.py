"""The web server freezes its boot-time heap before it forks the workers (`apis/gunicorn_conf.py`)."""

from __future__ import annotations

from pathlib import Path
from unittest import mock

from django.test import SimpleTestCase

from apis import gunicorn_conf

DOCKERFILE = (Path(__file__).resolve().parents[2] / "Dockerfile").read_text()


class GunicornHeapFreezeTests(SimpleTestCase):
    def test_when_ready_collects_first_and_then_freezes(self):
        server = mock.Mock()
        with mock.patch.object(gunicorn_conf, "gc") as gc:
            gc.get_freeze_count.return_value = 7
            gunicorn_conf.when_ready(server)
        self.assertEqual([c[0] for c in gc.mock_calls], ["collect", "freeze", "get_freeze_count"])
        server.log.info.assert_called_once()

    def test_the_server_loads_this_config_and_preloads_the_app(self):
        # Without `--preload` the master holds nothing worth freezing and the workers import
        # everything after the hook ran.
        self.assertIn("--config python:apis.gunicorn_conf", DOCKERFILE)
        self.assertIn("--preload", DOCKERFILE.split("CMD [", 1)[1])
