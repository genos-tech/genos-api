"""MIP-2756: how many cache commands one presence heartbeat costs, and what it leaves behind."""

from __future__ import annotations

from unittest import mock

from django.core.cache import cache
from django.test import SimpleTestCase

from origin.services import presence

# Each of these is one round trip in django-redis (`set_many` is one pipeline).
_COMMANDS = ("get", "set", "set_many", "delete", "delete_many", "get_many")


class PresenceBeatCost(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def trips(self, *args, **more):
        """The cache calls `mark_beat(*args)` makes. LocMem builds its `*_many` from the single
        calls, so only the outermost call of each is counted."""
        calls, depth = [], [0]

        def counted(name, real):
            def run(*a, **kw):
                if not depth[0]:
                    calls.append(name)
                depth[0] += 1
                try:
                    return real(*a, **kw)
                finally:
                    depth[0] -= 1

            return run

        patches = [mock.patch.object(cache, n, counted(n, getattr(cache, n))) for n in _COMMANDS]
        for p in patches:
            p.start()
        try:
            presence.mark_beat(*args, **more)
        finally:
            for p in reversed(patches):
                p.stop()
        return calls

    def test_a_beat_in_a_conversation_reads_once_and_writes_once(self):
        self.assertEqual(self.trips("u", "channel:a", "d"), ["get", "set_many"])
        self.assertEqual(self.trips("u", "channel:a", "d"), ["get", "set_many"])
        self.assertTrue(presence.is_device_visible("u", "d"))
        self.assertTrue(presence.has_visible_tab("u"))
        self.assertTrue(presence.is_viewing("u", "channel:a"))

    def test_moving_retracts_the_surface_left(self):
        presence.mark_beat("u", "channel:a", "d")
        self.assertEqual(self.trips("u", "channel:b", "d"), ["get", "delete", "set_many"])
        self.assertFalse(presence.is_viewing("u", "channel:a"))
        self.assertTrue(presence.is_viewing("u", "channel:b"))

    def test_outside_any_conversation_the_claim_goes_and_then_costs_one_read(self):
        presence.mark_beat("u", "channel:a", "d")
        self.assertEqual(self.trips("u", "", "d"), ["get", "delete_many", "set_many"])
        self.assertFalse(presence.is_viewing("u", "channel:a"))
        self.assertEqual(self.trips("u", "", "d"), ["get", "set_many"])
        self.assertTrue(presence.is_device_visible("u", "d"))

    def test_a_beat_from_a_computer_costs_nothing_more(self):
        self.assertEqual(self.trips("u", "channel:a", "d", computer=True), ["get", "set_many"])
        self.assertTrue(presence.is_computer_in_use("u"))

    def test_without_a_device_id_one_write(self):
        self.assertEqual(self.trips("u", "channel:a", ""), ["set_many"])
        self.assertTrue(presence.is_viewing("u", "channel:a"))
