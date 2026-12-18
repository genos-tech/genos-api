"""MIP-3356: `list_note_folders` finds a folder by `name` / `path` straight from the database
(a folder made a moment ago is found, which search only does after the reindex), puts a `path` on
every folder, and lists ONE folder's notes page by page without the 500-note cap of the tree.
"""

from __future__ import annotations

from unittest import mock

from django.contrib.auth import get_user_model

from origin.models.common.team_models import TeamMembers
from origin.models.note.common_note_models import NoteFolderPermission
from origin.models.note.personal_note_models import PersonalNoteFolder, PersonalNoteMaster
from origin.search_engine.agent.tools import ToolContext
from origin.search_engine.agent.tools.base import ToolError
from origin.search_engine.agent.tools.list_note_folders import LIST_NOTE_FOLDERS
from origin.tests.test_base import BaseAPITestCase
from origin.views.utils.note_role import ROLE_EDITOR, ROLE_OWNER


class FindFolderBase(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.other = get_user_model().objects.create_user(
            username="mate", email="mate@example.com", password="pw"
        )
        TeamMembers.objects.create(team=self.team, attendee=self.other)

    def ctx(self, user=None):
        return ToolContext(team_id=str(self.team.team_id), user_id=str((user or self.user).id))

    def run_tool(self, args, user=None):
        return LIST_NOTE_FOLDERS.run(args, self.ctx(user))

    def folder(self, name, parent=None, scope="personal", owner=None, visibility=None):
        owner = owner or self.user
        f = PersonalNoteFolder.objects.create(
            team=self.team,
            owner=owner,
            name=name,
            parent_folder_id=parent.folder_id if parent else None,
            scope=scope,
            visibility=visibility,
        )
        if scope == "team":
            NoteFolderPermission.objects.create(
                team=self.team, folder=f, user=owner, role_id=ROLE_OWNER
            )
        return f

    def note(self, title, folder, owner=None):
        return PersonalNoteMaster.objects.create(
            team=self.team, owner=owner or self.user, title=title, folder_id=folder.folder_id
        )


class FindByNameAndPathTests(FindFolderBase):
    def test_a_folder_made_a_moment_ago_is_found_by_name_with_its_path(self):
        dev = self.folder("Genos Dev")
        mk = self.folder("Marketing", dev)
        articles = self.folder("Articles", mk)
        out = self.run_tool({"name": "articles"})
        self.assertEqual([m["folder_id"] for m in out["matches"]], [articles.folder_id])
        self.assertEqual(out["matches"][0]["path"], "Genos Dev/Marketing/Articles")
        self.assertEqual(out["matches"][0]["space"], "my_notes")
        self.assertNotIn("notes", out["matches"][0])
        self.assertNotIn("_names", out["matches"][0])

    def test_name_is_contains_and_case_insensitive_exact_first(self):
        part = self.folder("Press articles 2026")
        exact = self.folder("Articles")
        out = self.run_tool({"name": "ARTICLES"})
        self.assertEqual(
            [m["folder_id"] for m in out["matches"]], [exact.folder_id, part.folder_id]
        )

    def test_path_full_or_last_segments_any_case(self):
        dev = self.folder("Genos Dev")
        mk = self.folder("Marketing", dev)
        articles = self.folder("Articles", mk)
        other = self.folder("Articles", self.folder("Archive"))
        for raw in ("Genos Dev/Marketing/Articles", "marketing > articles", "Marketing/Articles"):
            with self.subTest(path=raw):
                out = self.run_tool({"path": raw})
                self.assertEqual([m["folder_id"] for m in out["matches"]], [articles.folder_id])
        # A bare last name matches both; the path picks one.
        both = self.run_tool({"path": "Articles"})
        self.assertEqual(
            {m["folder_id"] for m in both["matches"]}, {articles.folder_id, other.folder_id}
        )

    def test_no_match_is_an_empty_list_not_an_error(self):
        self.folder("Specs")
        out = self.run_tool({"name": "nothing like it"})
        self.assertEqual(out["matches"], [])

    def test_team_folder_found_with_role_and_path(self):
        top = self.folder("Company", scope="team", visibility="public")
        sub = self.folder("Articles", top, scope="team")
        out = self.run_tool({"path": "Company/Articles"})
        self.assertEqual([m["folder_id"] for m in out["matches"]], [sub.folder_id])
        match = out["matches"][0]
        self.assertEqual((match["space"], match["your_role"]), ("team_notes", "owner"))
        self.assertTrue(match["can_add_notes"])
        self.assertEqual(match["path"], "Company/Articles")

    def test_the_tree_answer_carries_a_path_on_every_folder(self):
        top = self.folder("Top")
        sub = self.folder("Sub", top)
        team = self.folder("Shared", scope="team", visibility="public")
        out = self.run_tool({})
        paths = {f["folder_id"]: f["path"] for f in out["folders"]}
        self.assertEqual(paths, {top.folder_id: "Top", sub.folder_id: "Top/Sub"})
        self.assertEqual(out["team_folders"][0]["folder_id"], team.folder_id)
        self.assertEqual(out["team_folders"][0]["path"], "Shared")

    def test_other_peoples_my_notes_folders_are_never_found(self):
        self.folder("Secret plans", owner=self.other)
        self.assertEqual(self.run_tool({"name": "secret"})["matches"], [])

    def test_a_team_folder_without_access_is_never_found(self):
        self.folder("Board only", scope="team", owner=self.other, visibility="private")
        self.assertEqual(self.run_tool({"name": "board"})["matches"], [])

    def test_a_name_above_the_readers_reach_is_not_in_the_path(self):
        top = self.folder("Hidden parent", scope="team", owner=self.other, visibility="private")
        sub = self.folder("Open child", top, scope="team", owner=self.other, visibility="private")
        NoteFolderPermission.objects.create(
            team=self.team, folder=sub, user=self.user, role_id=ROLE_EDITOR
        )
        out = self.run_tool({"name": "open child"})
        self.assertEqual([m["folder_id"] for m in out["matches"]], [sub.folder_id])
        self.assertEqual(out["matches"][0]["path"], "Open child")
        self.assertNotIn("Hidden parent", str(out))
        self.assertEqual(self.run_tool({"name": "hidden parent"})["matches"], [])

    def test_the_match_list_is_capped(self):
        for i in range(60):
            self.folder(f"Batch {i}")
        out = self.run_tool({"name": "batch"})
        self.assertEqual(len(out["matches"]), 50)
        self.assertIn("60 folder(s) match", out["__summary__"])


class ListOneFolderTests(FindFolderBase):
    def test_pages_in_note_id_order_with_a_cursor_past_the_tree_cap(self):
        f = self.folder("Big")
        made = [self.note(f"Note {i:03d}", f) for i in range(7)]
        seen, cursor = [], None
        with mock.patch("origin.search_engine.agent.tools.list_note_folders._PAGE_SIZE", 3):
            for _ in range(10):
                args = {"folder_id": f.folder_id}
                if cursor:
                    args["cursor"] = cursor
                out = self.run_tool(args)
                seen += [n["note_id"] for n in out["notes"]]
                cursor = out.get("next_cursor")
                if not cursor:
                    break
        self.assertEqual(seen, sorted(n.note_id for n in made))
        self.assertEqual(out["folder"]["path"], "Big")

    def test_a_page_is_50_notes_and_the_cursor_walks_past_the_tree_cap(self):
        f = self.folder("Many")
        PersonalNoteMaster.objects.bulk_create(
            [
                PersonalNoteMaster(
                    team=self.team, owner=self.user, title=f"n{i}", folder_id=f.folder_id
                )
                for i in range(105)
            ]
        )
        sizes, cursor = [], None
        for _ in range(5):
            out = self.run_tool(
                {"folder_id": f.folder_id, **({"cursor": cursor} if cursor else {})}
            )
            sizes.append(len(out["notes"]))
            cursor = out.get("next_cursor")
            if not cursor:
                break
        self.assertEqual(sizes, [50, 50, 5])

    def test_note_title_contains_any_case_inside_the_folder_only(self):
        f = self.folder("Docs")
        g = self.folder("Other")
        want = self.note("Launch Plan Q1", f)
        self.note("Weekly notes", f)
        self.note("Launch plan elsewhere", g)
        out = self.run_tool({"folder_id": f.folder_id, "note_title": "LAUNCH plan"})
        self.assertEqual([n["note_id"] for n in out["notes"]], [want.note_id])

    def test_child_notes_are_not_listed(self):
        f = self.folder("Docs")
        root = self.note("Root", f)
        PersonalNoteMaster.objects.create(
            team=self.team,
            owner=self.user,
            title="Child",
            folder_id=f.folder_id,
            parent_note_id=root.note_id,
        )
        out = self.run_tool({"folder_id": f.folder_id})
        self.assertEqual([n["title"] for n in out["notes"]], ["Root"])

    def test_team_folder_lists_everyones_notes(self):
        f = self.folder("Shared", scope="team", visibility="public")
        mine = self.note("Mine", f)
        theirs = self.note("Theirs", f, owner=self.other)
        out = self.run_tool({"folder_id": f.folder_id})
        self.assertEqual({n["note_id"] for n in out["notes"]}, {mine.note_id, theirs.note_id})
        # A teammate with access reads the same folder.
        out2 = self.run_tool({"folder_id": f.folder_id}, user=self.other)
        self.assertEqual(len(out2["notes"]), 2)

    def test_somebody_elses_my_notes_folder_is_refused_in_the_same_words_as_a_missing_one(self):
        f = self.folder("Private", owner=self.other)
        self.note("Hers", f, owner=self.other)
        with self.assertRaises(ToolError) as denied:
            self.run_tool({"folder_id": f.folder_id})
        with self.assertRaises(ToolError) as missing:
            self.run_tool({"folder_id": 987654})
        self.assertIn("No folder", str(denied.exception))
        self.assertEqual(
            str(denied.exception).replace(str(f.folder_id), "N"),
            str(missing.exception).replace("987654", "N"),
        )

    def test_a_team_folder_the_caller_cannot_open_is_refused(self):
        f = self.folder("Board only", scope="team", owner=self.other, visibility="private")
        self.note("Minutes", f, owner=self.other)
        with self.assertRaises(ToolError):
            self.run_tool({"folder_id": f.folder_id})

    def test_a_folder_of_another_team_is_refused(self):
        f = self.folder("Mine")
        other_ctx = ToolContext(
            team_id="00000000-0000-0000-0000-000000000000", user_id=str(self.user.id)
        )
        with self.assertRaises(ToolError):
            LIST_NOTE_FOLDERS.run({"folder_id": f.folder_id}, other_ctx)

    def test_bad_arguments_are_refused_in_words(self):
        f = self.folder("Docs")
        for args in (
            {"folder_id": f.folder_id, "name": "x"},
            {"name": "x", "cursor": "5"},
            {"path": "/"},
            {"name": "   "},
            {"note_title": "x"},
            {"folder_id": f.folder_id, "cursor": "abc"},
        ):
            with self.subTest(args=args), self.assertRaises(ToolError):
                self.run_tool(args)

    def test_no_arguments_still_gives_the_whole_tree(self):
        f = self.folder("Docs")
        self.note("A", f)
        top = self.note("Loose", f)
        out = self.run_tool({})
        self.assertEqual(len(out["folders"][0]["notes"]), 2)
        self.assertIn(top.note_id, {n["note_id"] for n in out["folders"][0]["notes"]})
