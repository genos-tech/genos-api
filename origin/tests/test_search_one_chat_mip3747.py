"""Chat search inside one chat, and one result per message (MIP-3747).

The index is a stand-in built by the real chat chunker. `Index` applies the query's filters;
`EverythingIndex` ignores them all and hands back every chunk, so what still stays out there is
kept out by the database check.
"""

import uuid
from datetime import timedelta
from unittest import mock

from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember, Message
from origin.models.common.content_report_models import UserBlock
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.search_engine import message_search, quota
from origin.search_engine import search as engine
from origin.search_engine.chunkers.chat_chunker import iter_all_chat_chunks

from .block_support import said
from .test_base import BaseAPITestCase, User
from .test_quota_monthly import TEST_QUOTAS, _search_engine_with_quotas

URL = "/api/v2/search/"


def _words(clauses):
    """The `(text, is_prefix)` of each `multi_match` in the query."""
    if isinstance(clauses, dict):
        if "multi_match" in clauses:
            mm = clauses["multi_match"]
            return [(mm["query"], mm["type"] == "phrase_prefix")]
        return [w for value in clauses.values() for w in _words(value)]
    if isinstance(clauses, list):
        return [w for item in clauses for w in _words(item)]
    return []


def _passes(doc, clause):
    """Whether a document passes one filter clause, for the clauses the engine writes."""
    ((kind, body),) = clause.items()
    if kind in ("term", "terms"):
        ((field, wanted),) = body.items()
        wanted = wanted if isinstance(wanted, list) else [wanted]
        have = doc.get(field)
        have = have if isinstance(have, list) else [have]
        return any(value in wanted for value in have)
    if kind == "exists":
        return doc.get(body["field"]) not in (None, "", [])
    if kind == "range":
        ((field, bounds),) = body.items()
        value = doc.get(field) or ""
        return value >= bounds.get("gte", "") and ("lte" not in bounds or value <= bounds["lte"])
    must_not = body.get("must_not", [])
    should = body.get("should")
    if any(_passes(doc, c) for c in must_not):
        return False
    if not all(_passes(doc, c) for c in body.get("filter", [])):
        return False
    return should is None or any(_passes(doc, c) for c in should)


class Index:
    applies_filters = True

    def __init__(self):
        self.docs = [c.to_dict() for entity in iter_all_chat_chunks() for c in entity.chunks]
        self.bodies = []

    def search(self, index=None, body=None, **kwargs):
        self.bodies.append(body)
        filters = body["query"]["bool"]["filter"] if self.applies_filters else []
        words = _words(body["query"]["bool"]["must"])
        # One `multi_match` of the whole query (the grouped search) is any word; the
        # per-message query has one clause per word, and needs each.
        each = isinstance(body["query"]["bool"]["must"], list)
        hits = []
        for doc in self.docs:
            if not all(_passes(doc, c) for c in filters):
                continue
            text = doc["search_text"]
            found = [w for text_word, _ in words for w in text_word.split()]
            there = [w for w in found if w.casefold() in text.casefold()]
            if not there or (each and len(there) < len(found)):
                continue
            marked = text
            for word in there:
                at = marked.casefold().find(word.casefold())
                marked = (
                    f"{marked[:at]}\x02{marked[at : at + len(word)]}\x03{marked[at + len(word) :]}"
                )
            hits.append(
                {"_id": doc["chunk_id"], "_source": doc, "highlight": {"search_text": [marked]}}
            )
        for hit in hits:
            hit["sort"] = [hit["_source"].get("created_at") or "", hit["_id"]]
        hits.sort(key=lambda h: h["sort"], reverse=True)
        if after := body.get("search_after"):
            hits = [h for h in hits if h["sort"] < after]
        return {"hits": {"hits": hits[: body.get("size", 10)]}}


class EverythingIndex(Index):
    applies_filters = False


class ChatSearchBase(BaseAPITestCase):
    index_class = Index

    def setUp(self):
        super().setUp()
        self.chat = self.make_chat("Launch room", [self.user, self.user2])
        self.stranger = User.objects.create_user(
            username="stranger", email="stranger@example.com", password="pw-123456"
        )
        TeamMembers.objects.create(team=self.team, attendee=self.stranger)
        self.authenticate()

    def make_chat(self, title, people, *, team=None, kind=ChannelKind.GM):
        chat = Channel.objects.create(
            team=team or self.team, kind=kind, title=title, owner=people[0]
        )
        for person in people:
            ChannelMember.objects.create(channel=chat, user=person)
        return chat

    def say(self, text, *, chat=None, sender=None, root=None, days_ago=0, **more):
        chat = chat or self.chat
        seq = Message.all_rows.filter(channel=chat).count() + 1
        message = Message.objects.create(
            channel=chat,
            sender=sender or self.user,
            seq=seq,
            body=said(text),
            body_text=text,
            is_thread_reply=root is not None,
            thread_root=root,
            **more,
        )
        # Distinct times, in the order written.
        sent = timezone.now() - timedelta(days=days_ago, seconds=1000 - seq)
        Message.all_rows.filter(pk=message.pk).update(ts_sent_at=sent, ts_updated_at=sent)
        message.refresh_from_db()
        return message

    def ask(self, query, *, index=None, team=None, **options):
        index = index or self.index_class()
        body = {"query": query, "team_id": str((team or self.team).team_id), **options}
        with (
            mock.patch.object(message_search, "get_client", return_value=index),
            mock.patch.object(engine, "get_client", return_value=index),
        ):
            return self.client.post(URL, body, format="json")

    def found(self, query, **options):
        response = self.ask(query, per_message=True, **options)
        self.assertEqual(response.status_code, 200, response.content)
        return [row["message_id"] for row in response.json()["results"]]


class PerMessageTests(ChatSearchBase):
    def test_every_fitting_message_is_a_row_newest_first_with_its_writer(self):
        root = self.say("deploy the invoice export")
        reply = self.say("invoice export is done", sender=self.user2, root=root)
        later = self.say("invoice export broke again")
        response = self.ask("invoice export", chat_id=str(self.chat.id), per_message=True)
        data = response.json()
        rows = data["results"]
        self.assertEqual(
            [r["message_id"] for r in rows], [str(later.id), str(reply.id), str(root.id)]
        )
        self.assertFalse(data["has_more"])
        self.assertIs(data["per_message"], True)
        self.assertEqual(rows[1]["sender_id"], str(self.user2.id))
        self.assertEqual(rows[1]["sender_name"], "otheruser")
        self.assertEqual(rows[1]["thread_id"], str(root.id))
        self.assertIs(rows[1]["is_thread_reply"], True)
        # A thread's first message has its own id there, as the other chat rows do.
        self.assertEqual(rows[2]["thread_id"], str(root.id))
        self.assertEqual(rows[2]["message_id"], str(root.id))
        self.assertIsNone(rows[0]["thread_id"])
        self.assertEqual(rows[0]["snippet"], "invoice export broke again")
        self.assertEqual(rows[0]["title"], "Launch room")
        self.assertEqual(rows[0]["sent_at"], later.ts_sent_at.isoformat())

    def test_words_only_in_the_messages_before_are_no_result(self):
        first = self.say("the payment retry is broken")
        self.say("yes, ship it", sender=self.user2)
        self.assertEqual(self.found("payment"), [str(first.id)])

    def test_every_word_has_to_be_in_the_message(self):
        self.say("payment failed")
        both = self.say("payment retry failed")
        self.say("retry")
        self.assertEqual(self.found("payment retry"), [str(both.id)])

    def test_it_asks_no_model(self):
        self.say("invoice")
        no_model = AssertionError("a model was asked")
        with (
            mock.patch("origin.search_engine.embeddings._get_embedder", side_effect=no_model),
            mock.patch.object(engine, "embed_one", side_effect=no_model),
        ):
            self.assertEqual(len(self.found("invoice")), 1)

    def test_limit_and_has_more(self):
        for i in range(5):
            self.say(f"invoice {i}")
        data = self.ask("invoice", per_message=True, limit=3).json()
        self.assertEqual(len(data["results"]), 3)
        self.assertTrue(data["has_more"])
        data = self.ask("invoice", per_message=True, limit=5).json()
        self.assertFalse(data["has_more"])

    def test_a_page_of_candidates_without_a_result_is_followed_by_the_next(self):
        older = self.say("payment at the start")
        self.say("yes")
        self.say("no")
        index = Index()
        with mock.patch.object(message_search, "POOL", 2):
            data = self.ask("payment", index=index, per_message=True).json()
        self.assertEqual([r["message_id"] for r in data["results"]], [str(older.id)])
        self.assertEqual(len(index.bodies), 2)

    def test_no_more_than_the_allowed_pages_are_read(self):
        self.say("payment at the start")
        for i in range(4):
            self.say("payment" if i % 2 else "yes")
        index = Index()
        with mock.patch.object(message_search, "POOL", 1):
            data = self.ask("payment", index=index, per_message=True).json()
        self.assertEqual(len(index.bodies), message_search.MAX_PAGES)
        self.assertTrue(data["has_more"])

    def test_a_reply_since_indexing_is_shown_as_a_thread(self):
        root = self.say("invoice")
        index = Index()
        Message.objects.filter(pk=root.pk).update(reply_count=1)
        row = self.ask("invoice", index=index, per_message=True).json()["results"][0]
        self.assertEqual(row["thread_id"], str(root.id))

    def test_a_query_without_a_word_finds_nothing_and_asks_nothing(self):
        self.say("invoice ?!")
        index = Index()
        response = self.ask("?!", index=index, per_message=True)
        self.assertEqual(response.json()["results"], [])
        self.assertEqual(index.bodies, [])

    def test_the_query_sent_is_filtered_to_the_person_and_the_chat(self):
        self.say("invoice")
        index = Index()
        self.ask("invoice", index=index, chat_id=str(self.chat.id), per_message=True)
        filters = index.bodies[0]["query"]["bool"]["filter"]
        self.assertIn({"term": {"team_id": str(self.team.team_id)}}, filters)
        self.assertIn({"term": {"chat_id": str(self.chat.id)}}, filters)
        self.assertIn({"term": {"chunk_type": "chat_message"}}, filters)
        acl = next(
            f["terms"]["acl_user_ids"] for f in filters if "acl_user_ids" in f.get("terms", {})
        )
        self.assertIn(str(self.user.id), acl)

    def test_without_a_chat_every_chat_of_the_person_is_searched(self):
        other = self.make_chat("Side room", [self.user])
        one = self.say("invoice")
        two = self.say("invoice", chat=other)
        self.say("invoice", chat=self.make_chat("Not mine", [self.stranger]), sender=self.stranger)
        self.assertEqual(set(self.found("invoice")), {str(one.id), str(two.id)})

    def test_queries_do_not_grow_with_the_results(self):
        for i in range(2):
            self.say(f"invoice {i}", sender=self.user2 if i % 2 else self.user)
        index = Index()
        with CaptureQueriesContext(connection) as few:
            self.ask("invoice", index=index, chat_id=str(self.chat.id), per_message=True)
        for i in range(2, 40):
            root = self.say(f"invoice {i}", sender=self.user2 if i % 2 else self.user)
            if i % 5 == 0:
                self.say(f"invoice reply {i}", root=root)
        index = Index()
        with CaptureQueriesContext(connection) as many:
            response = self.ask(
                "invoice", index=index, chat_id=str(self.chat.id), per_message=True, limit=100
            )
        self.assertEqual(len(response.json()["results"]), 47)
        self.assertLessEqual(len(many), len(few), [q["sql"] for q in many.captured_queries])


class OnlyWhatThePersonMayReadTests(ChatSearchBase):
    """With `EverythingIndex` the index filters nothing, so only the database check is tested."""

    index_class = EverythingIndex

    def test_a_person_outside_the_chat_gets_the_answer_of_a_chat_that_does_not_exist(self):
        self.say("invoice secret")
        self.authenticate(self.stranger)
        outside = self.ask("invoice", chat_id=str(self.chat.id))
        nothing = self.ask("invoice", chat_id=str(uuid.uuid4()))
        junk = self.ask("invoice", chat_id="not-a-uuid")
        for response in (outside, nothing, junk):
            self.assertEqual(response.status_code, 404)
            self.assertEqual(response.json(), {"error": "Chat not found."})
        self.assertEqual(
            self.ask("invoice", chat_id=str(self.chat.id), per_message=True).status_code, 404
        )
        self.assertEqual(self.found("invoice"), [])

    def test_a_person_outside_the_team_gets_nothing(self):
        self.say("invoice secret")
        outsider = User.objects.create_user(
            username="outsider", email="out@example.com", password="pw-123456"
        )
        self.authenticate(outsider)
        for options in ({"per_message": True}, {"chat_id": str(self.chat.id)}):
            response = self.ask("invoice", **options)
            self.assertEqual(response.status_code, 404, response.content)
            self.assertNotIn("secret", response.content.decode())

    def test_a_member_who_left_the_chat_finds_nothing(self):
        self.say("invoice")
        ChannelMember.objects.filter(channel=self.chat, user=self.user).update(is_deleted=True)
        self.assertEqual(self.ask("invoice", chat_id=str(self.chat.id)).status_code, 404)
        self.assertEqual(self.found("invoice"), [])

    def test_a_deleted_chat_is_not_found(self):
        self.say("invoice")
        Channel.objects.filter(pk=self.chat.pk).update(is_deleted=True)
        self.assertEqual(self.ask("invoice", chat_id=str(self.chat.id)).status_code, 404)
        self.assertEqual(self.found("invoice"), [])

    def test_a_chat_of_another_team_is_not_found_from_this_one(self):
        elsewhere = TeamMaster.objects.create(team_name="Other", owner=self.user)
        TeamMembers.objects.create(team=elsewhere, attendee=self.user)
        chat = self.make_chat("Elsewhere", [self.user], team=elsewhere)
        self.say("invoice", chat=chat)
        self.assertEqual(self.ask("invoice", chat_id=str(chat.id)).status_code, 404)
        self.assertEqual(self.found("invoice"), [])
        response = self.ask("invoice", chat_id=str(chat.id), per_message=True, team=elsewhere)
        self.assertEqual(len(response.json()["results"]), 1)

    def test_a_deleted_message_is_gone_before_the_index_knows(self):
        kept = self.say("invoice kept")
        gone = self.say("invoice gone")
        index = EverythingIndex()
        Message.objects.filter(pk=gone.pk).update(deleted_at=timezone.now())
        self.assertEqual(self.found("invoice", index=index), [str(kept.id)])

    def test_an_edited_message_is_answered_with_its_words_of_now(self):
        message = self.say("invoice number 4411")
        index = EverythingIndex()
        Message.objects.filter(pk=message.pk).update(body=said("removed on purpose"))
        self.assertEqual(self.found("invoice", index=index), [])
        self.assertEqual(self.found("4411", index=index), [])

    def test_a_message_moved_to_a_chat_the_person_is_not_in_is_gone(self):
        message = self.say("invoice")
        index = EverythingIndex()
        hidden = self.make_chat("Not mine", [self.stranger])
        Message.objects.filter(pk=message.pk).update(channel=hidden, seq=99)
        self.assertEqual(self.found("invoice", index=index), [])
        self.assertEqual(self.found("invoice", index=index, chat_id=str(self.chat.id)), [])

    def test_another_chat_is_not_in_the_answer_of_one_chat(self):
        one = self.say("invoice")
        self.say("invoice", chat=self.make_chat("Side room", [self.user]))
        self.assertEqual(self.found("invoice", chat_id=str(self.chat.id)), [str(one.id)])

    def test_a_message_kept_for_its_sender_is_only_theirs(self):
        chat = self.make_chat("", [self.user, self.user2], kind=ChannelKind.DM)
        kept = self.say("invoice", chat=chat, sender=self.user2, withheld=True)
        index = EverythingIndex()
        self.assertEqual(self.found("invoice", index=index), [])
        self.authenticate(self.user2)
        self.assertEqual(self.found("invoice", index=index), [str(kept.id)])

    def test_messages_before_the_history_window_are_not_found(self):
        quota.invalidate_effective_tier([self.user.id])
        self.addCleanup(quota.invalidate_effective_tier, [self.user.id])
        with override_settings(SEARCH_ENGINE=_search_engine_with_quotas(TEST_QUOTAS)):
            new = self.say("invoice new")
            self.say("invoice old", days_ago=120)
            self.assertEqual(self.found("invoice"), [str(new.id)])

    @override_settings(REPORT_AND_BLOCK_ENABLED=True)
    def test_a_blocked_persons_message_is_marked(self):
        theirs = self.say("invoice theirs", sender=self.user2)
        mine = self.say("invoice mine")
        UserBlock.objects.create(blocker=self.user, blocked=self.user2)
        rows = self.ask("invoice", per_message=True).json()["results"]
        marks = {r["message_id"]: r.get("fromBlocked") for r in rows}
        self.assertEqual(marks, {str(theirs.id): True, str(mine.id): None})


class OneChatGroupedTests(ChatSearchBase):
    def test_a_chat_id_limits_the_usual_rows_to_that_chat(self):
        self.say("invoice")
        self.say("invoice", chat=self.make_chat("Side room", [self.user]))
        data = self.ask("invoice", chat_id=str(self.chat.id), use_vector=False).json()
        self.assertEqual([r["chat_id"] for r in data["results"]], [str(self.chat.id)])
        self.assertNotIn("per_message", data)

    def test_without_the_options_the_query_and_the_answer_are_as_before(self):
        self.say("invoice")
        self.say("invoice", chat=self.make_chat("Side room", [self.user]))
        plain, with_false = Index(), Index()
        first = self.ask("invoice", index=plain, use_vector=False).json()
        second = self.ask("invoice", index=with_false, use_vector=False, per_message=False).json()
        # The score of a row changes with the clock (freshness).
        for row in first["results"] + second["results"]:
            del row["score"]
        self.assertEqual(first, second)
        self.assertEqual(len(first["results"]), 2)
        for body in plain.bodies:
            self.assertNotIn("chat_id", str(body["query"]["bool"]["filter"]))

    def test_other_entity_types_with_the_options_are_refused(self):
        for options in ({"per_message": True}, {"chat_id": str(self.chat.id)}):
            response = self.ask("invoice", entity_types=["chat", "task"], **options)
            self.assertEqual(response.status_code, 400)
        ok = self.ask("invoice", entity_types=["chat"], per_message=True)
        self.assertEqual(ok.status_code, 200)


class MatchingTests(BaseAPITestCase):
    def marks(self, text, query, terms=()):
        return message_search._matched(text, message_search.words_of(query), list(terms))

    def test_word_forms_the_analyzers_found(self):
        for text, query, term in (
            ("two studies", "study", "studies"),
            ("we deploy now", "deployed", "deploy"),
            ("we deployed now", "deploying", "deployed"),
            ("he tries again", "try x", "tries"),
            ("they are making it", "make it", "making"),
            ("stopping here", "stop here", "stopping"),
            ("the deployment ran", "deploy ran", "deployment"),
        ):
            text = f"{text} x"
            self.assertIsNotNone(self.marks(text, query, [term]), (text, query))
        self.assertIsNotNone(self.marks("走った", "走る", ["走っ"]))

    def test_one_part_of_a_word_is_not_the_word(self):
        self.assertIsNone(self.marks("MIP is slow today", "MIP-739", ["mip", "739"]))
        self.assertIsNotNone(self.marks("see MIP-739", "MIP-739", ["mip", "739"]))
        self.assertIsNone(self.marks("cat food", "catalog", ["cat"]))

    def test_only_the_last_word_may_be_unfinished(self):
        self.assertIsNone(self.marks("catalog for the dog", "cat dog", ["cat", "dog"]))
        self.assertIsNotNone(self.marks("the cat and the dogma", "cat dog"))

    def test_a_latin_word_starts_a_word(self):
        self.assertIsNone(self.marks("concatenate", "cat"))
        self.assertEqual(self.marks("Catalog", "cat"), ["cat"])
        self.assertIsNotNone(self.marks("これはAPIです", "API"))

    def test_one_shared_character_is_no_japanese_form(self):
        self.assertIsNone(self.marks("要請を確認", "請求書", ["請"]))
        self.assertIsNone(self.marks("問題ない", "問い合わせ", ["問"]))
        self.assertIsNotNone(self.marks("サーバが落ちた", "サーバー", ["サーバ"]))

    def test_japanese_and_full_width(self):
        self.assertEqual(self.marks("請求書を送りました", "請求書"), ["請求書"])
        self.assertEqual(self.marks("ＡＰＩ error", "api"), ["api"])
        # A client marks the words as the message has them.
        self.assertEqual(message_search._as_written("ＡＰＩ error", ["api"]), ["ａｐｉ"])
        self.assertEqual(message_search._as_written("ｻｰﾊﾞが落ちた", ["サーバ"]), ["ｻｰﾊﾞ"])

    def test_punctuation_around_a_word(self):
        self.assertIsNotNone(self.marks("see MIP-739 today", "(MIP-739)"))
        self.assertIsNotNone(self.marks('the "quoted" word', '"quoted"'))

    def test_a_very_long_word_is_cut(self):
        words = message_search.words_of("!" * 100_000 + "a " + "b" * 100_000)
        self.assertEqual(words, ["b" * 100])

    def test_a_long_message_shows_the_part_that_matched(self):
        for filler in ("filler ", "…… "):
            text = filler * 300 + "the invoice is here " + filler * 300
            passage = message_search._passage(text, ["invoice"])
            self.assertIn("invoice", passage)
            self.assertTrue(passage.startswith("… ") and passage.endswith(" …"))
            self.assertLessEqual(len(passage), 280)
