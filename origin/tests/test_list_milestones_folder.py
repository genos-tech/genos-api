"""`list_milestones` for one milestone folder (MIP-3802).

`folder` takes a folder's name (any letter case) or id; `folders` says how many
milestones each folder holds; rows past a cut are read with `offset`.
"""

from __future__ import annotations

from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.milestone_models import MilestoneFolder, MilestoneMaster
from origin.search_engine.agent.tools import REGISTRY, ToolContext
from origin.search_engine.agent.tools.base import ToolError
from origin.views.public.mcp import limit_gate
from origin.views.public.mcp import tools as mcp_tools

from .test_base import BaseAPITestCase
from .test_mcp_result_limits import body_json, on, text_of
from .test_mcp_tier_limits import LimitsBase


def _project(case, name, member=True):
    project = ProjectMaster.objects.create(team=case.team, project_name=name, owner=case.user2)
    if member:
        ProjectMembers.objects.create(team=case.team, project=project, attendee=case.user)
    return project


def _folder(case, project, name):
    return MilestoneFolder.objects.create(team=case.team, project=project, name=name)


def _milestones(case, project, folder, count, status="Open", prefix="m"):
    MilestoneMaster.objects.bulk_create(
        MilestoneMaster(
            team=case.team,
            project=project,
            folder=folder,
            reporter=case.user,
            title=f"{prefix}-{i}",
            status=status,
        )
        for i in range(count)
    )


class FolderFilterTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.project = _project(self, "Alpha")
        self.other = _project(self, "Beta")
        self.hidden = _project(self, "Hidden", member=False)
        self.launch = _folder(self, self.project, "Launch Plan")
        self.growth = _folder(self, self.project, "Growth")
        self.secret = _folder(self, self.hidden, "Secret")
        _milestones(self, self.project, self.launch, 2, prefix="open")
        _milestones(self, self.project, self.launch, 1, status="Closed", prefix="closed")
        _milestones(self, self.project, self.launch, 1, status="Rejected", prefix="rejected")
        _milestones(self, self.project, self.growth, 1, prefix="growth")
        _milestones(self, self.project, None, 1, prefix="loose")
        _milestones(self, self.hidden, self.secret, 1, prefix="hidden")
        self.ctx = ToolContext(team_id=str(self.team.team_id), user_id=str(self.user.id))
        self.launch_titles = {"open-0", "open-1", "closed-0", "rejected-0"}

    def run_tool(self, **args):
        return REGISTRY["list_milestones"].run(args, self.ctx)

    def titles(self, **args):
        return {m["title"] for m in self.run_tool(**args)["milestones"]}

    def test_a_folder_by_name_in_any_case_gives_all_of_it_closed_ones_too(self):
        for name in ("Launch Plan", "launch plan", "  LAUNCH PLAN "):
            with self.subTest(name=name):
                self.assertEqual(self.titles(folder=name), self.launch_titles)

    def test_a_folder_by_id(self):
        for raw in (self.launch.folder_id, str(self.launch.folder_id)):
            with self.subTest(raw=raw):
                self.assertEqual(self.titles(folder=raw), self.launch_titles)

    def test_a_folder_named_with_digits_is_found_by_its_name(self):
        folder = _folder(self, self.project, "987654")
        _milestones(self, self.project, folder, 1, prefix="digits")
        self.assertEqual(self.titles(folder="987654"), {"digits-0"})

    def test_a_name_two_projects_use_gives_both_and_project_id_narrows(self):
        twin = _folder(self, self.other, "growth")
        _milestones(self, self.other, twin, 1, prefix="twin")
        self.assertEqual(self.titles(folder="Growth"), {"growth-0", "twin-0"})
        self.assertEqual(self.titles(folder="Growth", project_id=self.other.project_id), {"twin-0"})

    def test_the_folder_filter_works_with_the_status_filter(self):
        self.assertEqual(self.titles(folder="Launch Plan", status=["Closed"]), {"closed-0"})

    def test_an_unknown_folder_lists_the_folders_that_exist(self):
        out = self.run_tool(folder="Nope")
        self.assertEqual(out["milestones"], [])
        self.assertTrue(out["folder_not_found"])
        self.assertEqual({f["name"] for f in out["folders"]}, {"Launch Plan", "Growth"})
        self.assertIn("No such folder", out["__summary__"])

    def test_a_folder_of_a_project_the_caller_is_not_in_reads_as_unknown(self):
        for raw in ("Secret", self.secret.folder_id):
            with self.subTest(raw=raw):
                out = self.run_tool(folder=raw)
                self.assertEqual(out["milestones"], [])
                self.assertTrue(out["folder_not_found"])
                self.assertNotIn("Secret", {f["name"] for f in out["folders"]})

    def test_each_folder_says_how_many_milestones_it_holds_whatever_the_filters(self):
        out = self.run_tool(folder="Growth", status=["Closed"])
        counts = {f["name"]: (f["milestones_open"], f["milestones_total"]) for f in out["folders"]}
        self.assertEqual(counts, {"Launch Plan": (2, 4), "Growth": (1, 1)})

    def test_an_empty_folder_counts_zero(self):
        _folder(self, self.project, "Empty")
        out = self.run_tool(folder="empty")
        self.assertEqual(out["milestones"], [])
        self.assertNotIn("folder_not_found", out)
        row = next(f for f in out["folders"] if f["name"] == "Empty")
        self.assertEqual((row["milestones_open"], row["milestones_total"]), (0, 0))

    def test_one_call_gives_a_folder_of_more_than_the_usual_page(self):
        _milestones(self, self.project, self.growth, 70, prefix="many")
        out = self.run_tool(folder="Growth")
        self.assertEqual(len(out["milestones"]), 71)
        self.assertNotIn("next_offset", out)

    def test_a_cut_list_says_so_and_offset_reads_the_rest(self):
        _milestones(self, self.project, self.growth, 120, prefix="many")
        first = self.run_tool(folder="Growth")
        self.assertEqual(len(first["milestones"]), 100)
        self.assertEqual(first["next_offset"], 100)
        self.assertIn("next_offset", first["__summary__"])
        second = self.run_tool(folder="Growth", offset=first["next_offset"])
        self.assertEqual(len(second["milestones"]), 21)
        self.assertNotIn("next_offset", second)
        seen = [m["milestone_id"] for m in first["milestones"] + second["milestones"]]
        self.assertEqual(len(set(seen)), 121)

    def test_an_offset_that_is_not_a_number_is_refused(self):
        with self.assertRaises(ToolError):
            self.run_tool(offset="next")

    def test_an_offset_past_the_end_gives_no_rows(self):
        for offset in (500, 10**30):
            with self.subTest(offset=offset):
                self.assertEqual(self.run_tool(offset=offset)["milestones"], [])

    def test_without_the_new_arguments_a_short_list_has_no_new_keys(self):
        out = self.run_tool()
        self.assertEqual(set(out), {"project_id", "milestones", "folders", "__summary__"})


class FolderOverMcpTests(LimitsBase):
    mode = "off"

    def setUp(self):
        super().setUp()
        self.project = _project(self, "Alpha")
        self.folder = _folder(self, self.project, "Launch")
        _milestones(self, self.project, self.folder, 90, prefix="a long enough milestone title")

    def test_the_schema_publishes_folder_and_offset(self):
        props = mcp_tools.input_schema(mcp_tools.BY_NAME["list_milestones"])["properties"]
        self.assertEqual(props["folder"]["type"], "string")
        self.assertEqual(props["offset"]["type"], "integer")

    def test_an_answer_cut_by_size_says_where_to_read_on(self):
        with on():
            seen, offset = [], 0
            for _ in range(10):
                args = {"folder": "launch", "offset": offset}
                result = self._result(self._call("list_milestones", args))
                payload = body_json(text_of(result))
                seen += [m["milestone_id"] for m in payload["milestones"]]
                if "next_offset" not in payload:
                    break
                self.assertIn("offset", payload["truncated"]["next_call"])
                offset = payload["next_offset"]
        self.assertGreater(offset, 0, "the answers were cut")
        self.assertEqual(len(seen), 90)
        self.assertEqual(len(set(seen)), 90)


class FolderPageSizeTests(LimitsBase):
    def test_the_folder_default_stays_within_the_plans_page_size(self):
        self.rig(mcp_list_page_max=50)
        args, refusal = self._prepare({"folder": "Launch"})
        self.assertIsNone(refusal)
        self.assertEqual(args, {"folder": "Launch", "limit": 50})

    def test_a_call_without_a_folder_is_left_as_it_is(self):
        self.rig(mcp_list_page_max=50)
        args, _ = self._prepare({})
        self.assertEqual(args, {})

    def _prepare(self, arguments):
        ctx = ToolContext(team_id=str(self.team.team_id), user_id=str(self.user.id))
        return limit_gate.prepare("list_milestones", arguments, ctx, "write", True)
