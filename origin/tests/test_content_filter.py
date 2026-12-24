"""The check of a text and a file before they are sent (MIP-3630): what it finds and what it leaves.

Which writers call it is in `test_content_filter_paths`."""

import tempfile
from io import StringIO
from pathlib import Path
from unittest import mock

import requests
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import CommandError, call_command
from django.test import SimpleTestCase, override_settings

from origin.management.commands.refresh_scam_links import EVERYDAY, FEWEST, SOURCES
from origin.models.common.content_report_models import TeamAllowedWord
from origin.models.common.team_models import TeamMaster
from origin.services import content_filter
from origin.services.content_filter import files, link_list, words
from origin.tests.test_base import BaseAPITestCase
from origin.views.utils.upload_validation import check_attachment_upload

LISTED = ("evil.example.com", "shared-host.com/u/evil", "xn--e1afmkfd.com")
PROGRAM = b"MZ" + bytes(58) + (64).to_bytes(4, "little") + b"PE\0\0" + bytes(20)


def listed_links():
    """The list replaced by `LISTED`, so that no test needs a real scam address."""
    return mock.patch.object(link_list, "_records", return_value=link_list.pack(LISTED))


def line(*inline):
    content = [
        {"type": "text", "text": i, "styles": {}} if isinstance(i, str) else i for i in inline
    ]
    return {"type": "paragraph", "props": {}, "content": content, "children": []}


def link(href, text="here"):
    return {"type": "link", "href": href, "content": [{"type": "text", "text": text, "styles": {}}]}


@override_settings(REPORT_AND_BLOCK_ENABLED=True)
class LinkTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        patch = listed_links()
        patch.start()
        self.addCleanup(patch.stop)

    def found(self, *texts):
        refusal = content_filter.check_text(*texts, team_id=None)
        return refusal.kind if refusal else None

    def test_every_way_to_write_a_listed_page(self):
        for text in (
            "https://evil.example.com",
            "see http://EVIL.example.com:8080/pay?x=1#top.",
            "(https://www.evil.example.com/)",
            "evil.example.com/login",
            "https://" + "a." * 60 + "evil.example.com",
            "open evil.example.com now",
            "https://google.com@evil.example.com/",
            "https:\\\\evil.example.com\\a",
            "http:/evil.example.com",
            "https:evil.example.com",
            "_evil.example.com_",
            "пример.com/a",
            "見てпример.com/a です пример.com/a",
            "https://www.shared-host.com/u/evil",
            "https://evil%2Eexample.com/",
            "https://evil。example。com/",
            "https://ＥＶＩＬ.example.com/",
            "支払いはevil.example.comまで",
            "https://evil.example.com。確認してください",
            "https://пример.com/a",
            "[pay](https://evil.example.com)",
            "https://shared-host.com/u/evil",
            "https://shared-host.com/u/evil/?from=chat",
            "https://shared-host.com/u/ev%69l#a",
        ):
            with self.subTest(text=text):
                self.assertEqual(self.found(text), content_filter.LINK)
                self.assertEqual(self.found([line(text)]), content_filter.LINK)

    def test_every_place_of_a_link_in_a_body(self):
        bad = "https://evil.example.com/a"
        deep = {**line("fine"), "children": [{**line("x"), "children": [line(link(bad))]}]}
        for body in (
            [line("Look ", link(bad))],
            [line(link("https://ok.example.org", "evil.example.com"))],
            [deep],
            [{"type": "image", "props": {"url": bad}, "children": []}],
            [{"type": "file", "props": {"url": "/media/a", "name": "a", "caption": bad}}],
            [{"type": "table", "content": {"rows": [{"cells": [[link(bad)]]}]}}],
            [{"type": "table", "content": {"rows": [{"cells": [{"content": [link(bad)]}]}]}}],
            [{"type": "codeBlock", "content": bad}],
            [line("x", link("http:/evil.example.com"))],
            [line("x", link("\x01https://evil.example.com"))],
            # One address written in two styles.
            [line("https://evil.exa", {"type": "text", "text": "mple.com", "styles": {"bold": 1}})],
        ):
            with self.subTest(body=body):
                self.assertEqual(self.found(body), content_filter.LINK)

    def test_what_is_not_a_listed_page(self):
        for text in (
            "https://example.com/evil",
            "https://notevil.example.com",
            "https://evil.example.com.ok.org/",
            "https://shared-host.com/u/evil2",
            "https://shared-host.com/",
            "write to me@evil.example.com",
            "",
        ):
            with self.subTest(text=text):
                self.assertIsNone(self.found(text))

    def test_a_file_name_is_not_a_page(self):
        with mock.patch.object(
            link_list, "_records", return_value=link_list.pack(["main.rs", "deploy.sh"])
        ):
            self.assertIsNone(self.found("change main.rs and deploy.sh"))
            self.assertEqual(self.found("https://main.rs"), content_filter.LINK)
            self.assertEqual(self.found("main.rs/login"), content_filter.LINK)

    def test_a_body_of_any_shape_is_read_without_an_error(self):
        nested = tail = {"type": "paragraph", "children": []}
        for _ in range(20_000):
            tail["children"].append({"type": "paragraph", "children": []})
            tail = tail["children"][0]
        for body in (
            None,
            5,
            True,
            {},
            [None, 1, "x", [["y"]]],
            [{"type": 3, "props": [], "content": 4, "children": "z"}],
            [{"content": [{"type": "link", "href": 7, "content": None}, {"text": None}, 9]}],
            [{"props": {"url": ["a"], "name": {"b": 1}}, "type": "file"}],
            "https:// https://. http://[::1 https://%zz \ud800 .com a..b",
            [nested],
        ):
            self.assertIsNone(self.found(body))


@override_settings(REPORT_AND_BLOCK_ENABLED=True)
class WordTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        cache.clear()

    def found(self, *texts):
        refusal = content_filter.check_text(*texts, team_id=self.team.team_id)
        return refusal.found if refusal else None

    def test_a_word_in_each_language_of_the_app(self):
        for text, word in (
            ("What a FAGGOT!", "faggot"),
            ("eres un maricón.", "maricón"),
            ("sale bougnoule", "bougnoule"),
            ("هذا الزنجي هنا", "الزنجي"),
            ("वह कटुआ है", "कटुआ"),
            ("あの土人が", "土人"),
            ("ﾆｶﾞｰ", "ニガー"),
            ("那个支那猪说", "支那猪"),
            ("このfaggotは", "faggot"),
        ):
            with self.subTest(text=text):
                self.assertEqual(self.found(text), words.fold(word))
                self.assertEqual(self.found([line(text)]), words.fold(word))

    def test_the_same_word_written_to_look_different(self):
        for text in ("fag\u200bgot", "ｆａｇｇｏｔ", "_faggot_", "*Faggot*", "ma\u0301 faggot"):
            self.assertEqual(self.found(text), "faggot", text)
        self.assertEqual(self.found([line("fag", "got")]), "faggot")
        self.assertEqual(self.found("jail  bait"), "jail bait")
        self.assertEqual(self.found("marico\u0301n"), "maricón")
        self.assertEqual(self.found("الزِّنجي"), "الزنجي")

    def test_only_whole_words(self):
        for text in (
            "a niggardly snigger",
            "faggoting is a kind of stitch",
            "la mariconera",
            "风土人情",
            "कटुआरी",
            "Scunthorpe, Essex, damn, sex, shit",
        ):
            self.assertIsNone(self.found(text), text)

    def test_a_phrase_is_on_one_line(self):
        for body in ("in jail\nbait shop", [line("he is in jail"), line("bait shop is open")]):
            self.assertIsNone(self.found(body))

    def test_the_name_in_a_mention_is_not_the_writers_word(self):
        chip = {"type": "mention", "props": {"userId": "1", "userName": "Faggot"}}
        group = {"type": "mentionGroup", "props": {"groupId": "1", "groupName": "Faggot"}}
        self.assertIsNone(self.found([line("Hi ", chip)]))
        self.assertIsNone(self.found([line("Hi ", chip, group)], "Hi @Faggot @Faggot"))
        self.assertIsNone(self.found([line(chip)], "@Faggot"))

    def test_the_preview_is_read_for_what_the_body_does_not_say(self):
        body = [line("a s", "nigger", " ", link("https://ok.example.org", "x")), line("in jail")]
        body += [{**line("bait"), "children": [line("last")]}]
        self.assertIsNone(self.found(body, "a s nigger in jail bait last"))
        self.assertEqual(self.found(body, "a s nigger in jail bait last faggot"), "faggot")
        self.assertEqual(self.found([], "faggot"), "faggot")
        self.assertIsNone(self.found([line("x")], ["faggot"]))

    def test_a_team_allows_a_word_in_all_its_forms_and_no_other_team_does(self):
        other = TeamMaster.objects.create(team_name="Other", owner=self.user2)
        TeamAllowedWord.objects.create(team=other, word="faggot", added_by=self.user)
        self.assertEqual(self.found("two faggots"), "faggots")
        TeamAllowedWord.objects.create(team=self.team, word="faggot", added_by=self.user)
        self.assertIsNone(self.found("two faggots"))
        self.assertEqual(self.found("a faggot and a maricón"), "maricón")

    def test_a_query_only_when_a_word_is_found(self):
        with self.assertNumQueries(0):
            content_filter.check_text([line("Good morning")], "Good morning", team_id=self.team.pk)
        with self.assertNumQueries(1):
            self.found("faggot")

    def test_no_line_of_the_list_has_a_form_twice(self):
        _, lines = words._listed()
        self.assertGreater(len(lines), 40)
        rows = [
            [words.fold(w.strip()) for w in row.split(",")]
            for row in words.WORDS.read_text(encoding="utf-8").splitlines()
            if row.strip() and row[0] not in "#["
        ]
        forms = [form for row in rows for form in row]
        self.assertEqual(len(forms), len(set(forms)))
        for form in forms:
            self.assertEqual(self.found(f"« {form} »"), form)


class FileTests(BaseAPITestCase):
    @override_settings(REPORT_AND_BLOCK_ENABLED=True)
    def test_the_upload_gate_refuses_a_program_by_name_and_by_content(self):
        for name, content in (
            ("setup.exe", b"x"),
            ("Invoice.PDF.Scr", b"x"),
            ("a.bat. ", b"x"),
            ("holiday.jpg", PROGRAM),
            (
                "holiday.jpg",
                b"MZ" + bytes(58) + (5000).to_bytes(4, "little") + bytes(4936) + b"PE\0\0",
            ),
            ("a.LNK", b"x"),
        ):
            upload, res = check_attachment_upload(self.user, SimpleUploadedFile(name, content))
            self.assertIsNone(upload, name)
            self.assertEqual((res.status_code, res.data["code"]), (422, "filter_file"), name)

    @override_settings(REPORT_AND_BLOCK_ENABLED=True)
    def test_files_a_team_works_with_are_taken(self):
        for name in (
            "a.pdf",
            "a.zip",
            "a.docm",
            "run.sh",
            "x.js",
            "build.ps1",
            "a.dmg",
            "a.apk",
            "exe",
        ):
            upload, res = check_attachment_upload(
                self.user, SimpleUploadedFile(name, b"MZ but text")
            )
            self.assertIsNone(res, name)
            self.assertEqual(upload.display_name, name)

    @override_settings(REPORT_AND_BLOCK_ENABLED=True)
    def test_a_file_in_a_message_cannot_be_renamed_to_a_program(self):
        for name, kind in (("a.bat", content_filter.FILE), ("a.txt", None), ("by x.com", None)):
            body = [{"type": "file", "props": {"url": "/media/a", "name": name}, "children": []}]
            refusal = content_filter.check_text(body, team_id=None)
            self.assertEqual(refusal and refusal.kind, kind)

    @override_settings(REPORT_AND_BLOCK_ENABLED=False)
    def test_with_the_switch_off_every_file_is_taken(self):
        with mock.patch.object(files, "is_windows_program") as asked:
            _, res = check_attachment_upload(self.user, SimpleUploadedFile("setup.exe", PROGRAM))
        self.assertIsNone(res)
        asked.assert_not_called()


class SwitchAndCountTests(SimpleTestCase):
    def setUp(self):
        cache.clear()

    @override_settings(REPORT_AND_BLOCK_ENABLED=False)
    def test_with_the_switch_off_nothing_is_read(self):
        with mock.patch.object(content_filter, "_read") as read:
            self.assertIsNone(content_filter.check_text("faggot", team_id=None))
        read.assert_not_called()

    @override_settings(REPORT_AND_BLOCK_ENABLED=True)
    def test_only_a_number_is_kept_and_nothing_is_logged(self):
        with listed_links(), self.assertNoLogs(level="DEBUG"):
            content_filter.check_text("https://evil.example.com", team_id=None)
            content_filter.check_file("a.exe", None)
            content_filter.check_file("a.exe", None)
        with mock.patch.object(cache, "add", side_effect=ConnectionError):
            self.assertIsNotNone(content_filter.check_file("a.exe", None))
        counts = [content_filter.refused_count(kind) for kind in content_filter.KINDS]
        self.assertEqual(counts, [1, 2, 0])
        out = StringIO()
        call_command("content_filter_counts", days=2, stdout=out)
        *_, yesterday, today = out.getvalue().splitlines()
        self.assertIn("link=0  file=0  word=0", yesterday)
        self.assertIn("link=1  file=2  word=0", today)

    def test_the_sentence_never_has_the_word_or_the_link(self):
        for kind in content_filter.KINDS:
            refusal = content_filter.Refusal(kind, "xyzzy")
            self.assertNotIn("xyzzy", refusal.sentence)
            self.assertEqual(
                refusal.payload,
                {"error": refusal.sentence, "code": f"filter_{kind}", "found": "xyzzy"},
            )


class ShippedListTests(SimpleTestCase):
    def test_the_file_is_whole_and_sorted(self):
        data = (link_list.DATA / "scam_links.bin").read_bytes()
        size = link_list.RECORD
        self.assertEqual(len(data), link_list.about()["entries"] * size)
        self.assertGreater(len(data) // size, FEWEST)
        rows = [data[i : i + size] for i in range(0, len(data), size)]
        self.assertTrue(all(a < b for a, b in zip(rows, rows[1:])))

    def test_everyday_sites_are_not_on_it(self):
        for host in EVERYDAY:
            self.assertFalse(link_list.is_listed(f"https://www.{host}/a/b"), host)


class RefreshTests(SimpleTestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.write(
            {
                "phishing-domains-ACTIVE.txt": "www.bad.com\nknown.com\nhost.net\nbit.ly.\nnot a host\n"
                "forms.known.com\neu.store.org\nme.eu.store.org\ncity.store.org\n"
                + "".join(f"u{i}.host.net\n" for i in range(link_list.SHARED_HOST_CHILDREN)),
                "phishing-links-ACTIVE.txt": "https://bad.com/a\nhttps://www.known.com/evil\n",
                "majestic_million.csv": "GlobalRank,Domain\n1,known.com\n2,bit.ly\n",
                "public_suffix_list.dat": "// x\ncom\n*.store.org\n!city.store.org\n",
            }
        )

    def write(self, texts):
        self.assertEqual(set(texts), set(SOURCES))
        for name, text in texts.items():
            (self.dir / name).write_text(text)

    def run_small(self, *args, **limits):
        """The command on the few lines above, with the sizes it asks for lowered to them."""
        limits = {"FEWEST": 1, "FEWEST_WELL_KNOWN": 1, "FEWEST_SUFFIX_RULES": 1, **limits}
        with mock.patch.multiple("origin.management.commands.refresh_scam_links", **limits):
            call_command(
                "refresh_scam_links",
                *("--from", self.dir, "--to", self.dir, *args),
                stdout=StringIO(),
            )

    def current_list(self, entries):
        (self.dir / "scam_links.json").write_text(f'{{"entries": {entries}}}')

    def entries(self):
        return len((self.dir / "scam_links.bin").read_bytes()) // link_list.RECORD

    def test_shared_and_well_known_hosts_are_left_out_but_not_the_pages_on_them(self):
        self.run_small()
        records = (self.dir / "scam_links.bin").read_bytes()
        with mock.patch.object(link_list, "_records", return_value=records):
            for url in (
                *("bad.com", "x.bad.com/z", "u3.host.net", "known.com/evil", "www.known.com/evil"),
                *("me.eu.store.org", "city.store.org"),
            ):
                self.assertTrue(link_list.is_listed(url), url)
            for url in (
                *("known.com", "host.net", "z.host.net", "bit.ly/abc", "forms.known.com"),
                *("eu.store.org/bucket", "you.eu.store.org"),
            ):
                self.assertFalse(link_list.is_listed(url), url)

    def test_a_list_that_looks_wrong_is_not_written(self):
        with self.assertRaisesMessage(CommandError, "entries: not between"):
            self.run_small(FEWEST=1_000)
        self.assertFalse((self.dir / "scam_links.bin").exists())

    def test_a_cut_off_list_of_what_to_leave_out_is_not_used(self):
        for limit, name in (
            ("FEWEST_WELL_KNOWN", "majestic_million.csv"),
            ("FEWEST_SUFFIX_RULES", "public_suffix_list.dat"),
        ):
            with self.assertRaisesMessage(CommandError, f"{name} is not whole"):
                self.run_small(**{limit: 1_000})
        self.assertFalse((self.dir / "scam_links.bin").exists())

    def test_a_list_far_from_the_one_it_replaces_is_not_written(self):
        self.run_small()
        made = self.entries()
        (self.dir / "scam_links.bin").unlink()
        for before in (made * 2, made // 2):
            self.current_list(before)
            with self.assertRaisesMessage(CommandError, f"the list it replaces has {before}"):
                self.run_small()
            self.assertFalse((self.dir / "scam_links.bin").exists())

    def test_a_list_near_the_one_it_replaces_is_written(self):
        self.run_small()
        made = self.entries()
        for before in (made - 1, made + 1):
            self.current_list(before)
            self.run_small()
            self.assertEqual(self.entries(), made)

    def test_a_person_can_accept_a_new_size(self):
        self.current_list(1_000_000)
        self.run_small("--accept-size")
        self.assertGreater(self.entries(), 0)

    def test_a_download_that_fails_is_named(self):
        with (
            mock.patch(
                "origin.management.commands.refresh_scam_links.requests.get",
                side_effect=requests.ConnectionError("no route"),
            ),
            self.assertRaisesMessage(CommandError, "Could not download https://phish.co.za/"),
        ):
            call_command("refresh_scam_links", "--to", self.dir)
        self.assertFalse((self.dir / "scam_links.bin").exists())

    def test_a_download_with_another_checksum_is_not_written(self):
        with (
            mock.patch(
                "origin.management.commands.refresh_scam_links.Command._get",
                return_value=b"0" * 64 + b"  file",
            ),
            self.assertRaisesMessage(CommandError, "does not match its published checksum"),
        ):
            call_command("refresh_scam_links", "--to", self.dir)
