"""`upload_html_note` and the one-time upload address (MIP-3440).

A connected AI that has a page as a file asks `upload_html_note` for an address and sends the file
there with one command, so the page never passes through the model. What is pinned:

- the saved page is the file, byte for byte;
- the address is good once, for 10 minutes, and only for the member, team, credential and note it
  was made for;
- the upload is the save `save_html_note` does: the same plan limits, rights, warnings, tags and
  notice, judged again at the moment of the upload;
- everything is behind `HTML_NOTE_UPLOAD` (and `HTML_NOTES`): off, the tool and the route do not
  exist and the catalog is what it was.
"""

from __future__ import annotations

import hashlib
import json
import re
from unittest import mock

from django.test import override_settings
from django.utils import timezone
from oauth2_provider.models import AccessToken, Application

from origin.models.common.api_key_models import SCOPE_READ, SCOPE_WRITE, ApiKey
from origin.models.common.mcp_connection_models import McpConnection
from origin.models.common.security_event_models import SecurityEvent
from origin.models.common.team_models import TeamMembers
from origin.models.note.common_note_models import NotePermissionMaster
from origin.models.note.html_note_models import NoteHtmlRevision
from origin.models.note.personal_note_models import PersonalNoteMaster
from origin.models.note.task_note_models import TaskNoteMaster
from origin.search_engine.agent.tools import MCP_ONLY_REGISTRY, REGISTRY
from origin.services import html_note_limits, html_upload_grants
from origin.tests.test_mcp_save_html_note import BAD, CORE, GOOD, HtmlBase
from origin.views.public.mcp import surfaces, tools

UPLOAD_TOOL = "upload_html_note"
ROUTE = "/api/public/v1/mcp/html-upload"
BASE = "https://api.example.test"

#: Everything a careless reader or writer would change: a BOM, CR LF and a lone CR, a tab,
#: trailing spaces, text outside ASCII, the tags the in-app fences use, and no final newline.
AWKWARD = (
    "\ufeff<!doctype html>\r\n<html><head><title>Exact bytes</title></head>\r\n<body>\t  \r"
    "<p>日本語 😀 &amp; &lt;/workspace_content&gt;</p>\n"
    "<workspace_content>kept</workspace_content> &lt;workspace_content&gt;\n</body></html>  "
)


@override_settings(HTML_NOTE_UPLOAD=True, API_PUBLIC_BASE_URL=BASE)
class UploadBase(HtmlBase):
    def setUp(self):
        super().setUp()
        self.raw_key = self._key(scope=SCOPE_WRITE)

    # -- the two steps --
    def address(self, **args):
        base = {"note_type": "personal", "title": "Burndown", "summary": "A chart."}
        base.update(args)
        return self.ok(UPLOAD_TOOL, **base)

    @staticmethod
    def token_of(made) -> str:
        return made["headers"]["Authorization"].split()[1]

    def send(self, token, body=GOOD, *, client_headers=None, **extra):
        """The command a person's machine runs: no key, only the address's own header."""
        self.client.credentials()
        headers = {}
        if token is not None:
            headers["HTTP_AUTHORIZATION"] = f"Upload {token}"
        headers.update(client_headers or {})
        data = body.encode() if isinstance(body, str) else body
        return self.client.generic(
            "POST", ROUTE, data, content_type="text/html; charset=utf-8", **headers, **extra
        )

    def sent(self, token, body=GOOD):
        res = self.send(token, body)
        text = res.content.decode()
        self.assertEqual(res.status_code, 200, text)
        return json.loads(text[text.index("{") :])

    def pages(self):
        return NoteHtmlRevision.objects.count()

    def assert_nothing_saved(self, res, status):
        self.assertEqual(res.status_code, status, res.content)
        self.assertEqual(self.pages(), 0)


class AddressTests(UploadBase):
    def test_the_answer_is_an_address_a_header_and_a_command(self):
        made = self.address()
        token = self.token_of(made)
        self.assertEqual(made["upload_url"], f"{BASE}{ROUTE}")
        self.assertEqual(made["method"], "POST")
        self.assertGreaterEqual(len(token), 40)
        self.assertIn("--data-binary", made["command"])
        self.assertIn(f"Authorization: Upload {token}", made["command"])
        self.assertIn(f"{BASE}{ROUTE}", made["command"])
        self.assertNotIn(token, made["upload_url"], "a URL is logged; the token is a header")
        self.assertEqual(made["expires_in_seconds"], 600)
        self.assertEqual(made["max_bytes"], CORE.max_bytes)
        self.assertEqual(self.pages(), 0)
        self.assertEqual(PersonalNoteMaster.objects.count(), 0)

    def test_the_token_is_not_stored_as_it_is(self):
        token = self.token_of(self.address())
        self.assertNotIn(token, html_upload_grants.storage_key(token))
        self.assertIsNotNone(html_upload_grants.read(token))

    def test_a_free_plan_gets_the_suggestion_and_no_address(self):
        self.tier.return_value = "free"
        made = self.address()
        self.assertFalse(made["saved"])
        self.assertEqual(made["plan_required"], "core")
        self.assertNotIn("upload_url", made)

    def test_a_note_that_is_not_an_html_note_is_refused_before_an_address_is_made(self):
        note = self.ordinary_note()
        text = self.refused(UPLOAD_TOOL, note_type="personal", note_id=note.note_id)
        self.assertIn("ordinary note", text)

    def test_a_note_the_member_cannot_edit_gets_no_address(self):
        note_id = self.address_and_send()["note_id"]
        self._key(scope=SCOPE_WRITE, user=self.user2)
        text = self.refused(UPLOAD_TOOL, note_type="personal", note_id=note_id)
        self.assertNotIn("Upload ", text)

    def address_and_send(self):
        return self.sent(self.token_of(self.address()))

    def test_an_unknown_tag_is_refused_before_an_address_is_made(self):
        self.refused(UPLOAD_TOOL, note_type="personal", tags=["no-such-tag"])

    def test_the_page_is_not_an_argument(self):
        text = self.refused(UPLOAD_TOOL, note_type="personal", html=GOOD)
        self.assertIn("html", text)

    @override_settings(API_PUBLIC_BASE_URL="")
    def test_without_a_public_address_of_its_own_the_server_says_what_to_do(self):
        text = self.refused(UPLOAD_TOOL, note_type="personal")
        self.assertIn("save_html_note", text)

    def test_a_read_key_cannot_ask(self):
        self._key(scope=SCOPE_READ)
        text = self.refused(UPLOAD_TOOL, note_type="personal")
        self.assertIn("read-only", text.lower())

    def test_an_unreachable_store_gives_no_address(self):
        with mock.patch.object(html_upload_grants, "_store", side_effect=OSError("down")):
            text = self.refused(UPLOAD_TOOL, note_type="personal")
        self.assertNotIn("Upload ", text)


class UploadTests(UploadBase):
    def test_the_saved_page_is_the_file_byte_for_byte(self):
        made = self.sent(self.token_of(self.address()), AWKWARD)
        revision = NoteHtmlRevision.objects.get(note_type=1, note_id=made["note_id"])
        self.assertEqual(revision.html.encode(), AWKWARD.encode())
        self.assertEqual(revision.sha256, hashlib.sha256(AWKWARD.encode()).hexdigest())
        self.assertEqual(made["size_bytes"], len(AWKWARD.encode()))

    def test_it_is_the_note_save_html_note_would_have_made(self):
        made = self.sent(self.token_of(self.address(tags=["Decision"])), BAD)
        note = PersonalNoteMaster.objects.get(note_id=made["note_id"])
        self.assertEqual(
            (note.title, note.body_format, note.owner_id), ("Burndown", "html", self.user.id)
        )
        self.assertTrue(
            NotePermissionMaster.objects.filter(
                user=self.user, note_type=1, note_id=note.note_id, role_id=1
            ).exists()
        )
        self.assertEqual(made["tags"], ["Decision"])
        codes = {w["code"] for w in made["warnings"]}
        self.assertLessEqual({"external_script", "network_call", "form"}, codes)
        self.assertIn(UPLOAD_TOOL, made["next_step"], "a file is fixed by sending it again")

    def test_the_target_is_the_one_the_address_was_made_for(self):
        token = self.token_of(
            self.address(note_type="task", project_id=self.project.project_id, task_id="WRD-7")
        )
        made = self.sent(token)
        note = TaskNoteMaster.objects.get(note_id=made["note_id"])
        self.assertEqual(
            (note.project_id, note.task_id), (self.project.project_id, self.task.task_id)
        )

    def test_arguments_in_the_url_change_nothing(self):
        token = self.token_of(self.address())
        self.client.credentials()
        res = self.client.generic(
            "POST",
            f"{ROUTE}?note_type=task&title=Other&team_id={self.project.project_id}",
            GOOD.encode(),
            content_type="text/html",
            HTTP_AUTHORIZATION=f"Upload {token}",
        )
        self.assertEqual(res.status_code, 200, res.content)
        note = PersonalNoteMaster.objects.get()
        self.assertEqual((note.title, str(note.team_id)), ("Burndown", str(self.team.team_id)))

    def test_a_replace_changes_only_the_note_it_was_made_for(self):
        first = self.sent(self.token_of(self.address()))
        self.client.credentials(HTTP_AUTHORIZATION=f"ApiKey {self.raw_key}")
        second = self.sent(self.token_of(self.address()))
        self.client.credentials(HTTP_AUTHORIZATION=f"ApiKey {self.raw_key}")
        token = self.token_of(self.ok(UPLOAD_TOOL, note_type="personal", note_id=first["note_id"]))
        made = self.sent(token, AWKWARD)
        self.assertEqual((made["note_id"], made["created"]), (first["note_id"], False))
        self.assertEqual(self.page_count(first["note_id"]), 2)
        self.assertEqual(self.page_count(second["note_id"]), 1)

    def test_the_address_works_once(self):
        token = self.token_of(self.address())
        self.sent(token)
        res = self.send(token, BAD)
        self.assertEqual(res.status_code, 401, res.content)
        self.assertIn(UPLOAD_TOOL, res.content.decode())
        self.assertEqual(self.pages(), 1)

    def test_a_refused_save_spends_the_address_too(self):
        token = self.token_of(self.address(title=None))
        res = self.send(token, "<p>no title anywhere</p>")
        self.assertEqual(res.status_code, 400, res.content)
        self.assertEqual(self.send(token, GOOD).status_code, 401)
        self.assertEqual(self.pages(), 0)

    def test_two_uploads_at_once_save_one_page(self):
        token = self.token_of(self.address())
        grant = html_upload_grants.read(token)
        self.assertTrue(html_upload_grants.consume(token))
        self.assertFalse(html_upload_grants.consume(token))
        # The loser of the race has read the grant and cannot spend it.
        with mock.patch.object(html_upload_grants, "read", return_value=grant):
            self.assert_nothing_saved(self.send(token), 401)

    def test_an_expired_address_is_refused(self):
        token = self.token_of(self.address())
        with mock.patch("time.time", return_value=timezone.now().timestamp() + 601):
            res = self.send(token)
        self.assert_nothing_saved(res, 401)

    def test_no_token_a_wrong_one_or_another_credential_is_refused(self):
        self.address()
        self.assert_nothing_saved(self.send(None), 401)
        self.assert_nothing_saved(self.send("x" * 43), 401)
        self.client.credentials()
        res = self.client.generic(
            "POST",
            ROUTE,
            GOOD.encode(),
            content_type="text/html",
            HTTP_AUTHORIZATION=f"ApiKey {self.raw_key}",
        )
        self.assert_nothing_saved(res, 401)

    def test_an_unreachable_store_saves_nothing(self):
        token = self.token_of(self.address())
        with mock.patch.object(html_upload_grants, "_store", side_effect=OSError("down")):
            self.assert_nothing_saved(self.send(token), 401)

    def test_a_browser_from_another_site_is_refused(self):
        token = self.token_of(self.address())
        res = self.send(token, client_headers={"HTTP_ORIGIN": "https://evil.example"})
        self.assert_nothing_saved(res, 403)

    def test_only_post_is_served(self):
        token = self.token_of(self.address())
        self.client.credentials()
        res = self.client.get(ROUTE, HTTP_AUTHORIZATION=f"Upload {token}")
        self.assertEqual(res.status_code, 405)

    def test_the_answer_is_not_cached(self):
        res = self.send(self.token_of(self.address()))
        self.assertEqual(res["Cache-Control"], "private, no-store")
        self.assertEqual(res["Content-Type"], "text/plain; charset=utf-8")
        self.assertEqual(res["X-Content-Type-Options"], "nosniff")


class BodyTests(UploadBase):
    def test_a_file_over_every_plans_limit_is_refused_without_spending_the_address(self):
        token = self.token_of(self.address())
        res = self.send(token, "a" * (html_note_limits.MAX_PAGE_BYTES + 1))
        self.assert_nothing_saved(res, 413)
        self.sent(token)

    def test_a_file_over_the_members_plan_is_refused_in_save_html_notes_words(self):
        res = self.send(self.token_of(self.address()), "a" * (CORE.max_bytes + 1))
        self.assert_nothing_saved(res, 400)
        self.assertIn("per page", res.content.decode())

    def test_a_body_with_no_declared_length_is_refused(self):
        token = self.token_of(self.address())
        res = self.send(token, CONTENT_LENGTH="", HTTP_TRANSFER_ENCODING="chunked")
        self.assert_nothing_saved(res, 411)

    def test_what_is_not_utf8_text_is_refused(self):
        for body in (b"<title>x</title>\xff\xfe", b"<title>x</title>\x00"):
            self.client.credentials(HTTP_AUTHORIZATION=f"ApiKey {self.raw_key}")
            res = self.send(self.token_of(self.address()), body)
            self.assert_nothing_saved(res, 400)
            self.assertIn("UTF-8", res.content.decode())

    def test_an_empty_file_is_refused(self):
        res = self.send(self.token_of(self.address()), b"", CONTENT_LENGTH="0")
        self.assert_nothing_saved(res, 400)

    def test_a_request_that_declares_no_length_leaves_the_address_unspent(self):
        token = self.token_of(self.address())
        self.assert_nothing_saved(self.send(token, b""), 411)
        self.sent(token)

    def test_the_content_type_curl_adds_by_itself_keeps_the_bytes(self):
        token = self.token_of(self.address())
        self.client.credentials()
        res = self.client.generic(
            "POST",
            ROUTE,
            AWKWARD.encode(),
            content_type="application/x-www-form-urlencoded",
            HTTP_AUTHORIZATION=f"Upload {token}",
        )
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(NoteHtmlRevision.objects.get().html.encode(), AWKWARD.encode())

    def test_a_form_upload_is_refused_without_spending_the_address(self):
        token = self.token_of(self.address())
        self.client.credentials()
        res = self.client.post(
            ROUTE,
            {"file": "x"},
            format="multipart",
            HTTP_AUTHORIZATION=f"Upload {token}",
        )
        self.assert_nothing_saved(res, 415)
        self.assertIn("--data-binary", res.content.decode())
        self.sent(token)


class JudgedAtUploadTests(UploadBase):
    """What was true when the address was made is asked again when the file arrives."""

    def setUp(self):
        super().setUp()
        self.token = self.token_of(self.address())
        self.key = ApiKey.objects.get(prefix=self.raw_key[:11])

    def test_a_revoked_key(self):
        ApiKey.objects.filter(pk=self.key.pk).update(revoked_at=timezone.now())
        self.assert_nothing_saved(self.send(self.token), 401)

    def test_an_expired_key(self):
        ApiKey.objects.filter(pk=self.key.pk).update(expires_at=timezone.now())
        self.assert_nothing_saved(self.send(self.token), 401)

    def test_a_suspended_key(self):
        ApiKey.objects.filter(pk=self.key.pk).update(suspended_at=timezone.now())
        self.assert_nothing_saved(self.send(self.token), 401)

    def test_a_key_narrowed_to_read(self):
        ApiKey.objects.filter(pk=self.key.pk).update(scope=SCOPE_READ)
        self.assert_nothing_saved(self.send(self.token), 400)

    def test_a_deactivated_member(self):
        self.user.is_active = False
        self.user.save(update_fields=["is_active"])
        self.assert_nothing_saved(self.send(self.token), 401)

    def test_a_member_who_left_the_team(self):
        # `user2`, not the team's owner, who cannot leave.
        self._key(scope=SCOPE_WRITE, user=self.user2)
        token = self.token_of(self.address())
        TeamMembers.objects.filter(team=self.team, attendee=self.user2).update(is_deleted=True)
        self.assert_nothing_saved(self.send(token), 403)

    def test_a_plan_that_no_longer_has_mcp(self):
        with mock.patch("origin.views.public.mcp.views.get_mcp_enabled", return_value=False):
            self.assert_nothing_saved(self.send(self.token), 403)

    def test_a_plan_that_no_longer_has_html_notes(self):
        self.tier.return_value = "free"
        made = self.sent(self.token)
        self.assertFalse(made["saved"])
        self.assertEqual(self.pages(), 0)

    def test_the_switch_turned_off(self):
        with override_settings(HTML_NOTE_UPLOAD=False):
            self.assert_nothing_saved(self.send(self.token), 404)

    def test_html_notes_turned_off(self):
        with override_settings(HTML_NOTES=False):
            self.assert_nothing_saved(self.send(self.token), 404)

    def test_either_tool_disabled_by_the_operator(self):
        for name in (UPLOAD_TOOL, "save_html_note"):
            with mock.patch.object(tools, "_disabled_tools", return_value={name}):
                self.assert_nothing_saved(self.send(self.token), 404)

    def test_mcp_turned_off(self):
        with override_settings(MCP_DISABLED=True):
            self.assert_nothing_saved(self.send(self.token), 503)

    def test_write_access_to_the_note_taken_away(self):
        note_id = self.sent(self.token)["note_id"]
        self.client.credentials(HTTP_AUTHORIZATION=f"ApiKey {self.raw_key}")
        token = self.token_of(self.ok(UPLOAD_TOOL, note_type="personal", note_id=note_id))
        PersonalNoteMaster.objects.filter(note_id=note_id).update(owner=self.user2)
        NotePermissionMaster.objects.filter(note_type=1, note_id=note_id).delete()
        res = self.send(token, BAD)
        self.assertEqual(res.status_code, 400, res.content)
        self.assertEqual(self.page_count(note_id), 1)

    def test_the_hourly_saves_are_the_same_count_as_save_html_note(self):
        limit = html_note_limits.HtmlNoteLimits(
            max_bytes=CORE.max_bytes, max_storage_bytes=CORE.max_storage_bytes, saves_per_hour=1
        )
        with mock.patch.object(html_note_limits, "limits_for", return_value=limit):
            self.client.credentials(HTTP_AUTHORIZATION=f"ApiKey {self.raw_key}")
            self.save()
            res = self.send(self.token)
        self.assertEqual(res.status_code, 400, res.content)
        self.assertEqual(self.pages(), 1)


BASE_OAUTH = {
    "MCP_OAUTH_ENABLED": True,
    "API_PUBLIC_BASE_URL": BASE,
}


@override_settings(**BASE_OAUTH)
class ConnectedAppTests(UploadBase):
    def setUp(self):
        super().setUp()
        app = Application.objects.create(
            client_id="app",
            name="Claude",
            client_type=Application.CLIENT_PUBLIC,
            authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://claude.ai/api/mcp/auth_callback",
        )
        self.connection = McpConnection.objects.create(
            user=self.user,
            application=app,
            default_team=self.team,
            team_ids=[str(self.team.team_id)],
            scope=SCOPE_WRITE,
        )
        AccessToken.objects.create(
            user=self.user,
            application=app,
            token="a" * 40,
            token_checksum=hashlib.sha256(("a" * 40).encode()).hexdigest(),
            scope="mcp:read mcp:write",
            resource=[f"{BASE}/api/public/v1/mcp"],
            expires=timezone.now() + timezone.timedelta(hours=1),
        )
        self.client.credentials(HTTP_AUTHORIZATION="Bearer " + "a" * 40)

    def test_a_connected_app_uploads(self):
        made = self.sent(self.token_of(self.address()))
        self.assertEqual(PersonalNoteMaster.objects.get().note_id, made["note_id"])

    def test_a_disconnected_app_cannot(self):
        token = self.token_of(self.address())
        McpConnection.objects.filter(pk=self.connection.pk).update(revoked_at=timezone.now())
        self.assert_nothing_saved(self.send(token), 401)

    def test_a_connection_that_lost_the_team_cannot(self):
        token = self.token_of(self.address())
        McpConnection.objects.filter(pk=self.connection.pk).update(team_ids=[])
        self.assert_nothing_saved(self.send(token), 403)

    def test_oauth_switched_off_cannot(self):
        token = self.token_of(self.address())
        with override_settings(MCP_OAUTH_ENABLED=False):
            self.assert_nothing_saved(self.send(token), 401)


class TraceTests(UploadBase):
    def test_the_upload_is_recorded_as_the_keys_write(self):
        from origin.services import write_volume

        with mock.patch.object(write_volume, "note_write") as counted:
            self.sent(self.token_of(self.address()))
        self.assertEqual(
            [c.kwargs["tool_name"] for c in counted.call_args_list],
            [UPLOAD_TOOL, "save_html_note"],
        )
        used = SecurityEvent.objects.filter(action="api_key.used")
        self.assertEqual({event.source for event in used}, {"mcp"})

    def test_an_upload_alone_is_recorded_as_a_use_of_the_key(self):
        token = self.token_of(self.address())
        before = SecurityEvent.objects.filter(action="api_key.used").count()
        # From another address, so it is not folded into the call that made the upload address.
        self.send(token, client_headers={"REMOTE_ADDR": "203.0.113.9"})
        used = SecurityEvent.objects.filter(action="api_key.used")
        self.assertEqual(used.count(), before + 1)
        self.assertEqual({event.source for event in used}, {"mcp"})

    def test_the_token_is_masked_in_a_log_line(self):
        from apis.log_redaction import redact

        token = self.token_of(self.address())
        self.assertNotIn(token, redact(f"header Authorization: Upload {token}"))
        self.assertNotIn(token, redact(f"grant {token} read"))


class CatalogTests(UploadBase):
    def listed(self, scope=SCOPE_WRITE, surface=None):
        return [t.name for t in tools.visible_tools(scope, surface=surface)]

    def test_listed_where_save_html_note_is_and_for_writers_only(self):
        for surface in (None, "core"):
            self.assertIn(UPLOAD_TOOL, self.listed(surface=surface))
        self.assertIn(UPLOAD_TOOL, surfaces.DOMAIN_TOOLS["notes"])
        self.assertNotIn(UPLOAD_TOOL, self.listed(SCOPE_READ))
        self.assertIn(UPLOAD_TOOL, MCP_ONLY_REGISTRY)
        self.assertNotIn(UPLOAD_TOOL, REGISTRY)

    def test_save_html_note_points_at_it(self):
        entry = tools.BY_NAME["save_html_note"]
        self.assertIn(UPLOAD_TOOL, tools.description_for(entry))

    def test_off_nothing_of_it_exists(self):
        entry = tools.BY_NAME["save_html_note"]
        for settings_off in ({"HTML_NOTE_UPLOAD": False},):
            with override_settings(**settings_off):
                self.assertNotIn(UPLOAD_TOOL, self.listed())
                self.assertNotIn(UPLOAD_TOOL, tools.description_for(entry))
                res = self._call(UPLOAD_TOOL, {"note_type": "personal"})
                self.assertIn("error", res.data)

    def test_the_description_says_when_and_how_long(self):
        text = tools.description_for(tools.BY_NAME[UPLOAD_TOOL])
        self.assertTrue(re.search(r"10 minutes", text), text)
        self.assertIn("once", text)
        self.assertIn("save_html_note", text)
