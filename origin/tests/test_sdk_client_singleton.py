"""The model and embedding SDK clients are built once per process, even when the first calls race.

A fresh gunicorn worker can take two requests at once. If both build a client, the one that loses is
garbage-collected and its `__del__` closes the HTTP pool under the other thread's call in flight
("Cannot send a request, as the client has been closed"); a load test saw an agent step fail that way
right after a worker recycle.
"""

import threading
import time
from unittest import mock

from django.test import SimpleTestCase

from origin.search_engine.embeddings import openai_embedder, vertex_embedder
from origin.search_engine.llm import claude_client, gemini_client, openai_client

MODULES = (gemini_client, claude_client, openai_client, vertex_embedder, openai_embedder)


class SdkClientSingletonTests(SimpleTestCase):
    def _race(self, module, threads=8):
        built = []

        def slow_build():
            time.sleep(0.05)  # long enough for every thread to pass the first `is None` check
            client = object()
            built.append(client)
            return client

        got = []
        start = threading.Barrier(threads)

        def first_call():
            start.wait()
            got.append(module._get_client())

        with (
            mock.patch.object(module, "_client", None),
            mock.patch.object(module, "_build_client", slow_build),
        ):
            workers = [threading.Thread(target=first_call) for _ in range(threads)]
            for w in workers:
                w.start()
            for w in workers:
                w.join()
        return built, got

    def test_concurrent_first_calls_build_one_client(self):
        for module in MODULES:
            with self.subTest(module=module.__name__):
                built, got = self._race(module)
                self.assertEqual(len(built), 1)
                self.assertEqual(len(got), 8)
                self.assertTrue(all(c is built[0] for c in got))

    def test_later_calls_reuse_the_client_without_building(self):
        for module in MODULES:
            with self.subTest(module=module.__name__):
                existing = object()
                build = mock.Mock()
                with (
                    mock.patch.object(module, "_client", existing),
                    mock.patch.object(module, "_build_client", build),
                ):
                    self.assertIs(module._get_client(), existing)
                build.assert_not_called()
