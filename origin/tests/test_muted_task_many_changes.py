"""One muted task does not silence a notice about many AI changes (MIP-4170)."""

from types import SimpleNamespace

from django.test import SimpleTestCase

from origin.services.webpush_gating import _activity_targets


class ManyChangesTargetTests(SimpleTestCase):
    def task_of(self, **meta):
        return _activity_targets(SimpleNamespace(meta=meta, surface_type=None))["task"]

    def test_a_notice_about_one_task_is_the_tasks_to_silence(self):
        self.assertEqual(self.task_of(aiApp=True, taskId=7, count=1), 7)

    def test_a_notice_about_several_is_no_one_tasks(self):
        self.assertIsNone(self.task_of(aiApp=True, taskId=7, count=2))
        self.assertIsNone(self.task_of(aiApp=True, taskId=7, count=12, bulk=True))

    def test_other_rows_are_unchanged(self):
        self.assertEqual(self.task_of(taskId=7, count=3), 7)
