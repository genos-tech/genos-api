"""The Genos Guide (seeded user-manual my-notes, per user per team).

Properties pinned: every member gets their OWN copy on join (that's what
makes the manual retrievable by everyone's Spotlight under note ACLs);
the membership stamp makes seeding once-per-membership — including after
the user deletes the folder (hard recursive delete) — and repeat
/team/join/ calls (every team switch) stay cheap no-ops; a guide failure
never breaks a join; demo users are excluded.
"""

from unittest import mock

from rest_framework import status

from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.note.common_note_models import NotePermissionMaster
from origin.models.note.personal_note_models import PersonalNoteFolder, PersonalNoteMaster
from origin.services.guide_notes import (
    GUIDE_FOLDER_NAME,
    GUIDE_NOTES,
    JAPANESE_GUIDE_FOLDER_NAME,
    JAPANESE_GUIDE_NOTES,
    current_guide_notes,
    seed_guide_notes,
)
from origin.tests.test_base import BaseAPITestCase

JOIN_URL = "/api/v2/team/join/"


def _mock_reindex():
    return mock.patch("origin.services.demo_seeder.kick_off_demo_reindex")


class GuideNotesContentTests(BaseAPITestCase):
    """The guide is a large hand-authored body of text that reaches users
    without anyone reviewing the rendered result, and Spotlight cites it
    as the manual. These are the failures that would ship silently.
    """

    def test_every_note_has_a_title_and_a_body(self):
        for guide_notes in (GUIDE_NOTES, JAPANESE_GUIDE_NOTES):
            for title, body in guide_notes:
                self.assertTrue(title.strip(), "a guide note has an empty title")
                self.assertTrue(body, f"guide note {title!r} has an empty body")

    def test_titles_are_unique(self):
        # Duplicated titles make a citation ambiguous ("see the settings
        # page" — which one?) and look like a copy-paste accident in the
        # user's own note list.
        for guide_notes in (GUIDE_NOTES, JAPANESE_GUIDE_NOTES):
            titles = [title for title, _ in guide_notes]
            self.assertEqual(len(titles), len(set(titles)))

    def test_no_note_body_contains_an_empty_text_block(self):
        # `_body` emits a trailing blank paragraph per section by design;
        # an empty HEADING or bullet instead means a section was left
        # half-written.
        for guide_notes in (GUIDE_NOTES, JAPANESE_GUIDE_NOTES):
            for title, body in guide_notes:
                for block in body:
                    if block.get("type") == "paragraph":
                        continue
                    text = "".join(item.get("text", "") for item in block.get("content", []) or [])
                    self.assertTrue(
                        text.strip(),
                        f"guide note {title!r} has an empty {block.get('type')} block",
                    )

    def test_both_editions_have_the_same_number_of_notes(self):
        self.assertEqual(len(JAPANESE_GUIDE_NOTES), len(GUIDE_NOTES))


class GuideNotesOnJoinTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        # A second team the fixture user is NOT a member of, owned by
        # someone else — used for the "caller adds a third party" case.
        self.other_team = TeamMaster.objects.create(
            team_name="Other", team_email="other@example.com", owner=self.user2
        )
        # A team the fixture user OWNS but has no membership row for.
        # This is the shape of a freshly created team (TeamMasterView.post
        # writes no TeamMembers row), and since `/team/join/` was closed
        # to unsolicited self-joins it is the only way a self-join still
        # CREATES a membership — which is what the seeding hook keys on.
        # A genuine invitee reaches the same code path one step later:
        # they accept the invite, the client switches them into the team,
        # and that switch hits the already-a-member branch below.
        self.fresh_team = TeamMaster.objects.create(
            team_name="Freshly Created", team_email="fresh@example.com", owner=self.user
        )

    def _join(self, user, team, attendee=None):
        self.authenticate(user)
        with _mock_reindex() as self.reindex:
            return self.client.post(
                JOIN_URL,
                {"team_id": str(team.team_id), "attendee_id": str((attendee or user).id)},
                format="json",
            )

    def _guide_notes(self, user, team, folder_name=GUIDE_FOLDER_NAME):
        return PersonalNoteMaster.objects.filter(
            team=team, owner=user, folder_id__isnull=False
        ).filter(
            folder_id__in=PersonalNoteFolder.objects.filter(
                team=team, owner=user, name=folder_name
            ).values_list("folder_id", flat=True)
        )

    def _guide_folders(self, user, team):
        return sorted(
            PersonalNoteFolder.objects.filter(
                team=team,
                owner=user,
                name__in=(GUIDE_FOLDER_NAME, JAPANESE_GUIDE_FOLDER_NAME),
            ).values_list("name", flat=True)
        )

    def test_new_membership_seeds_the_guide(self):
        resp = self._join(self.user, self.fresh_team)
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED)
        notes = self._guide_notes(self.user, self.fresh_team)
        self.assertEqual(notes.count(), len(current_guide_notes("en")))
        self.assertEqual(self._guide_folders(self.user, self.fresh_team), [GUIDE_FOLDER_NAME])
        # Owner-role rows exist (the note APIs 403 without them).
        self.assertEqual(
            NotePermissionMaster.objects.filter(
                team=self.fresh_team,
                user=self.user,
                note_id__in=list(notes.values_list("note_id", flat=True)),
            ).count(),
            len(current_guide_notes("en")),
        )
        member = TeamMembers.objects.get(team=self.fresh_team, attendee=self.user)
        self.assertIsNotNone(member.guide_seeded_at)

    def test_a_japanese_member_gets_the_japanese_guide_only(self):
        self.user.language = "ja"
        self.user.save(update_fields=["language"])

        self._join(self.user, self.fresh_team)

        self.assertEqual(
            self._guide_folders(self.user, self.fresh_team), [JAPANESE_GUIDE_FOLDER_NAME]
        )
        self.assertEqual(
            self._guide_notes(self.user, self.fresh_team, JAPANESE_GUIDE_FOLDER_NAME).count(),
            len(current_guide_notes("ja")),
        )

    def test_the_language_the_app_shows_decides_over_the_account(self):
        self.user.language = "ja"
        self.user.save(update_fields=["language"])
        self.authenticate(self.user)
        with _mock_reindex():
            self.client.post(
                JOIN_URL,
                {
                    "team_id": str(self.fresh_team.team_id),
                    "attendee_id": str(self.user.id),
                    "language": "fr",
                },
                format="json",
            )

        self.assertEqual(self._guide_folders(self.user, self.fresh_team), [GUIDE_FOLDER_NAME])

    def test_without_an_account_language_the_browsers_decides(self):
        self.authenticate(self.user)
        with _mock_reindex():
            self.client.post(
                JOIN_URL,
                {"team_id": str(self.fresh_team.team_id), "attendee_id": str(self.user.id)},
                format="json",
                HTTP_ACCEPT_LANGUAGE="ja-JP,ja;q=0.9,en;q=0.8",
            )

        self.assertEqual(
            self._guide_folders(self.user, self.fresh_team), [JAPANESE_GUIDE_FOLDER_NAME]
        )

    def test_guide_seed_indexes_only_the_notes_of_that_team(self):
        """MIP-2374: a join must not re-chunk the busy channels of a team that already exists."""
        self._join(self.user, self.fresh_team)
        self.reindex.assert_called_once_with(
            self.fresh_team.team_id, entity_types=("note", "note_folder")
        )
        self._join(self.user, self.fresh_team)  # a repeat seeds nothing, so indexes nothing
        self.reindex.assert_not_called()

    def test_existing_member_picks_the_guide_up_on_next_switch(self):
        # The fixture already made self.user a member of self.team — the
        # every-team-switch join call is where existing users get theirs.
        resp = self._join(self.user, self.team)
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED)
        self.assertEqual(
            self._guide_notes(self.user, self.team).count(), len(current_guide_notes("en"))
        )

    def test_repeat_joins_do_not_duplicate(self):
        self._join(self.user, self.team)
        self._join(self.user, self.team)
        self.assertEqual(
            self._guide_notes(self.user, self.team).count(), len(current_guide_notes("en"))
        )
        self.assertEqual(self._guide_folders(self.user, self.team), [GUIDE_FOLDER_NAME])

    def test_a_later_join_in_another_language_adds_nothing(self):
        self._join(self.user, self.team)
        self.user.language = "ja"
        self.user.save(update_fields=["language"])

        self._join(self.user, self.team)

        self.assertEqual(self._guide_folders(self.user, self.team), [GUIDE_FOLDER_NAME])

    def test_a_member_with_both_editions_keeps_both_and_a_deleted_one_stays_deleted(self):
        self._join(self.user, self.team)
        seed_guide_notes(self.user, self.team, force=True)
        self.assertFalse(seed_guide_notes(self.user, self.team))
        self.assertEqual(
            self._guide_folders(self.user, self.team),
            sorted((GUIDE_FOLDER_NAME, JAPANESE_GUIDE_FOLDER_NAME)),
        )
        japanese_folder = PersonalNoteFolder.objects.get(
            team=self.team, owner=self.user, name=JAPANESE_GUIDE_FOLDER_NAME
        )
        PersonalNoteMaster.objects.filter(folder_id=japanese_folder.folder_id).delete()
        japanese_folder.delete()

        self.assertFalse(seed_guide_notes(self.user, self.team))
        self.assertEqual(self._guide_folders(self.user, self.team), [GUIDE_FOLDER_NAME])

    def test_deleted_guide_stays_deleted(self):
        # Personal-folder deletion is a HARD recursive delete; the
        # membership stamp is what stops the next team switch from
        # re-ambushing the user with a fresh copy.
        self._join(self.user, self.team)
        PersonalNoteFolder.objects.filter(
            team=self.team,
            owner=self.user,
            name__in=(GUIDE_FOLDER_NAME, JAPANESE_GUIDE_FOLDER_NAME),
        ).delete()
        PersonalNoteMaster.objects.filter(team=self.team, owner=self.user).delete()
        self._join(self.user, self.team)
        self.assertEqual(self._guide_notes(self.user, self.team).count(), 0)
        # force=True is the deliberate re-seed lever.
        seed_guide_notes(self.user, self.team, force=True)
        self.assertEqual(
            self._guide_notes(self.user, self.team).count(), len(current_guide_notes("en"))
        )
        self.assertEqual(
            self._guide_notes(self.user, self.team, JAPANESE_GUIDE_FOLDER_NAME).count(),
            len(current_guide_notes("ja")),
        )

    def test_joining_someone_else_seeds_nothing(self):
        # Caller ≠ attendee: notes are personal, so nobody gets seeded.
        resp = self._join(self.user2, self.other_team, attendee=self.user)
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED)
        self.assertEqual(self._guide_notes(self.user, self.other_team).count(), 0)
        self.assertEqual(self._guide_notes(self.user2, self.other_team).count(), 0)

    def test_each_member_gets_their_own_copy(self):
        self._join(self.user, self.team)
        self._join(self.user2, self.team)
        for user in (self.user, self.user2):
            self.assertEqual(
                self._guide_notes(user, self.team).count(), len(current_guide_notes("en"))
            )

    def test_demo_users_are_excluded(self):
        self.user.is_demo = True
        self.user.save(update_fields=["is_demo"])
        resp = self._join(self.user, self.fresh_team)
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED)
        self.assertEqual(self._guide_notes(self.user, self.fresh_team).count(), 0)

    def test_guide_failure_never_breaks_a_join(self):
        with mock.patch(
            "origin.services.guide_notes.seed_guide_notes",
            side_effect=RuntimeError("boom"),
        ):
            resp = self._join(self.user, self.fresh_team)
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED)
        self.assertTrue(
            TeamMembers.objects.filter(team=self.fresh_team, attendee=self.user).exists()
        )
