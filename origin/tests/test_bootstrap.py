"""`GET /api/v2/bootstrap/` (MIP-2720): every part is the endpoint's own answer, to the same caller."""

from unittest import mock
from urllib.parse import parse_qsl, urlsplit

from django.urls import resolve
from rest_framework.settings import api_settings

from origin.tests.cross_team_fixtures import CrossTeamTestCase
from origin.views.common import bootstrap_views as bv

URL = "/api/v2/bootstrap/"

ALL_PATHS = [
    path
    for parts in (bv.USER_PARTS, bv.SELF_PARTS, bv.TEAM_PARTS, bv.PROJECT_PARTS)
    for path, _query in parts
]


def _without_clock(data):
    if isinstance(data, dict):
        return {key: value for key, value in data.items() if key != "server_time"}
    return data


class BootstrapTests(CrossTeamTestCase):
    def bootstrap(self, user, **params):
        self.authenticate(user)
        res = self.client.get(URL, params)
        self.assertEqual(res.status_code, 200)
        return res.json()["parts"]

    def params(self):
        return {"team_id": str(self.team_a.team_id), "project_id": self.project.project_id}

    def asked(self, user):
        """Each endpoint the bootstrap runs, as a client would ask it for team A's project."""
        for parts, value in (
            (bv.USER_PARTS, None),
            (bv.SELF_PARTS, str(user.pk)),
            (bv.TEAM_PARTS, str(self.team_a.team_id)),
            (bv.PROJECT_PARTS, self.project.project_id),
        ):
            yield from bv._filled(parts, value)

    def assert_same_as_each_endpoint(self, user):
        got = {
            part["url"].split("?")[0]: part["data"]
            for part in self.bootstrap(user, **self.params())
        }
        self.authenticate(user)
        for path, query in self.asked(user):
            direct = self.client.get(path, query)
            if direct.status_code != 200:
                self.assertNotIn(path, got, f"{path} answers {direct.status_code} directly")
                continue
            self.assertIn(path, got)
            if path != "/api/v2/user/me/":  # carries a signed image URL that may differ by time
                self.assertEqual(_without_clock(got[path]), _without_clock(direct.json()), path)
        return got

    def test_a_member_gets_what_each_endpoint_answers(self):
        got = self.assert_same_as_each_endpoint(self.a_owner)
        self.assertEqual(set(got), set(ALL_PATHS))

    def test_an_outsider_gets_no_more_than_each_endpoint_would_give(self):
        self.assert_same_as_each_endpoint(self.c_owner)

    def test_the_mention_group_part_has_the_query_the_app_asks_with(self):
        # The client uses a part only when path and query match its own request exactly
        # (`getMentionGroups` in genos-frontend `src/services/mentionGroupsApi.ts`).
        urls = [part["url"] for part in self.bootstrap(self.a_owner, **self.params())]
        (url,) = [u for u in urls if urlsplit(u).path == "/api/v2/mention-group/"]
        self.assertEqual(
            sorted(parse_qsl(urlsplit(url).query)),
            [("include", "lockPlace"), ("team_id", str(self.team_a.team_id))],
        )

    def test_the_perf_line_says_what_each_part_cost(self):
        with self.assertLogs("origin.perf", "INFO") as logs:
            urls = [part["url"] for part in self.bootstrap(self.a_owner, **self.params())]
        (line,) = [m for m in logs.output if "route=api/v2/bootstrap/ " in m]
        entries = line.split(" parts=")[1].split(",")
        self.assertEqual(len(entries), len(ALL_PATHS))
        self.assertEqual(len(urls), len(ALL_PATHS))
        for entry, path in zip(entries, [urlsplit(u).path for u in urls], strict=True):
            self.assertRegex(entry, rf"^{path.removeprefix('/api/').strip('/')}:\d+/\d+/\d+$")
        # Paths only: no id of the caller's, no team, no query string.
        self.assertNotIn(str(self.team_a.team_id), line)
        self.assertNotIn("?", line)

    def test_a_refused_part_is_left_out(self):
        got = {part["url"].split("?")[0] for part in self.bootstrap(self.c_owner, **self.params())}
        self.assertNotIn("/api/v2/sprint/config/", got)

    def test_a_part_that_raises_is_left_out_and_counted_as_a_server_error(self):
        with (
            mock.patch(
                "origin.views.common.team_views.CheckTeamExistsView.get", side_effect=RuntimeError
            ),
            mock.patch.object(bv, "note_server_error") as counted,
        ):
            urls = [part["url"] for part in self.bootstrap(self.a_owner, **self.params())]
        self.assertFalse([u for u in urls if u.startswith("/api/v2/team/exist/")])
        self.assertIn("/api/v2/user/me/", urls)
        counted.assert_called_once_with(mock.ANY, 500)

    def test_signing_in_is_required(self):
        self.client.force_authenticate(user=None)
        self.assertEqual(self.client.get(URL).status_code, 401)

    def test_without_a_team_or_project_only_the_callers_own_parts_are_read(self):
        urls = [part["url"] for part in self.bootstrap(self.a_owner)]
        self.assertFalse([u for u in urls if "team_id" in u or "project_id" in u])

    def test_every_part_authenticates_the_way_the_bootstrap_does(self):
        # The sub-request is handed the caller as already authenticated, which would silently widen
        # an endpoint that accepts something else (or nothing).
        default = list(api_settings.DEFAULT_AUTHENTICATION_CLASSES)
        for path in ALL_PATHS:
            self.assertEqual(
                list(resolve(path).func.view_class.authentication_classes), default, path
            )
