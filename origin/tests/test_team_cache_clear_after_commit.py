"""The cached team list is cleared again once a membership change commits."""

from django.core.cache import cache
from django.db import transaction

from origin.models.common.team_models import TeamMembers
from origin.tests.cross_team_fixtures import CrossTeamTestCase


class TeamListClearedAfterCommitTests(CrossTeamTestCase):
    def test_a_copy_cached_before_the_commit_is_cleared_by_it(self):
        member = self.a_editor
        key = f"team:my_teams:{member.id}"
        row = TeamMembers.objects.get(team_id=self.team_a.team_id, attendee_id=member.id)
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            row.delete()
            cache.set(key, "stale", 60)  # a read that landed before the commit
        self.assertEqual(cache.get(key), "stale")
        for callback in callbacks:
            callback()
        self.assertIsNone(cache.get(key))

    def test_the_clear_covers_the_other_members_and_the_member_info_keys(self):
        owner_key = f"team:my_teams:{self.a_owner.id}"
        info_key = f"team:member_info:{self.team_a.team_id}:{self.a_editor.id}:0"
        row = TeamMembers.objects.get(team_id=self.team_a.team_id, attendee_id=self.a_editor.id)
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            row.delete()
            cache.set(owner_key, "stale", 60)
            cache.set(info_key, "stale", 60)
        for callback in callbacks:
            callback()
        self.assertIsNone(cache.get(owner_key))
        self.assertIsNone(cache.get(info_key))

    def test_a_rolled_back_change_runs_nothing_extra(self):
        key = f"team:my_teams:{self.a_owner.id}"
        try:
            with transaction.atomic():
                TeamMembers.objects.filter(attendee_id=self.a_editor.id).first().delete()
                raise RuntimeError("roll back")
        except RuntimeError:
            pass
        cache.set(key, "kept", 60)
        self.assertEqual(cache.get(key), "kept")

    def test_a_team_write_is_cleared_again_by_its_commit(self):
        key = f"team:my_teams:{self.a_editor.id}"
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            self.team_a.save(update_fields=["ts_updated_at"])
            cache.set(key, "stale", 60)  # a read that landed before the commit
        for callback in callbacks:
            callback()
        self.assertIsNone(cache.get(key))
