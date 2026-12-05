"""getMyTeams on every page load: the roster of the teams a caller reaches from outside costs the
same queries however many there are, and names exactly the people the per-team rules name
(MIP-2748)."""

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext

from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember
from origin.models.common.team_models import (
    ExternalGrant,
    ShareStatus,
    TeamConnection,
    TeamMaster,
    TeamMembers,
)
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.services.team_connection import normalize_team_pair
from origin.tests.test_base import BaseAPITestCase
from origin.views.utils.scope_guards import (
    external_visible_user_ids,
    guest_visible_user_ids,
    shell_visible_user_ids,
)

User = get_user_model()


class MyTeamsQueries(BaseAPITestCase):
    def _user(self, name):
        return User.objects.create_user(username=name, email=f"{name}@e.com", password="pw")

    def _connect(self, team):
        lo, hi = normalize_team_pair(team.team_id, self.team.team_id)
        return TeamConnection.objects.create(
            team_lo_id=lo, team_hi_id=hi, requested_by_team=team, status=ShareStatus.ACTIVE
        )

    def _host(self, name, *, project=True, channel=False):
        """A team the caller is not in, reached through a project and/or a shared group chat."""
        owner = self._user(f"{name}own")
        mate = self._user(f"{name}mate")
        self._user(f"{name}hidden")
        team = TeamMaster.objects.create(
            team_name=name, team_email=f"{name}@e.com", owner=owner
        )
        TeamMembers.objects.create(team=team, attendee=owner)
        TeamMembers.objects.create(team=team, attendee=mate)
        if project:
            p = ProjectMaster.objects.create(team=team, project_name=name, owner=owner)
            ProjectMembers.objects.create(team=team, project=p, attendee=self.user)
            ProjectMembers.objects.create(team=team, project=p, attendee=mate)
        if channel:
            c = Channel.objects.create(team=team, kind=ChannelKind.GM, title=name)
            ChannelMember.objects.create(channel=c, user=owner)
            ChannelMember.objects.create(channel=c, user=self.user)
            ExternalGrant.objects.create(
                connection=self._connect(team),
                owner_team=team,
                guest_team=self.team,
                object_type=ExternalGrant.ObjectType.CHANNEL,
                object_id=str(c.pk),
                status=ShareStatus.ACTIVE,
            )
        return team

    def _count(self):
        cache.clear()
        self.authenticate(self.user)
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(f"/api/v2/team/getMyTeams/?user_id={self.user.id}")
        self.assertEqual(response.status_code, 200)
        return len(queries.captured_queries), response.data

    def test_batched_visibility_equals_the_per_team_rules(self):
        teams = [
            self._host("a"),
            self._host("b", channel=True),
            self._host("c", project=False, channel=True),
            self.team,
        ]
        ids = [t.team_id for t in teams]
        batched = shell_visible_user_ids(ids, str(self.user.id))
        for tid in ids:
            self.assertEqual(
                batched[str(tid)],
                guest_visible_user_ids(tid, str(self.user.id))
                | external_visible_user_ids(tid, str(self.user.id)),
                tid,
            )
        self.assertTrue(batched[str(ids[2])])
        self.assertEqual(batched[str(self.team.team_id)], set())

    def test_the_shells_name_only_shared_people(self):
        self._host("a")
        _, data = self._count()
        shell = next(t for t in data if t["isGuest"])
        self.assertEqual({m["userName"] for m in shell["teamMembers"]}, {"aown", "amate"})

    def test_queries_do_not_grow_with_the_number_of_project_guest_teams(self):
        self._host("a")
        one, _ = self._count()
        for name in ("b", "c", "d"):
            self._host(name)
        four, data = self._count()
        self.assertEqual(len([t for t in data if t["isGuest"]]), 4)
        self.assertEqual(four, one)
        self.assertLessEqual(four, 14)
