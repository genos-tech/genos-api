"""Every notification does what the list says (MIP-4125).

`fixtures/notification_cases.json` lists every case: what happened, who did it, and what shows in
Genos, as a card on the computer, on the phone and by email, or nothing and why. Each case is made
to happen for real here (`notification_events.py`), and what leaves the server is compared with the
list. genos-frontend, genos-desktop and genos-mobile keep a copy of both files and take it from
there: what left the server (`notification_traffic.json`) goes through their real code.

A new kind of notification, or a new place that sends one, fails here until its cases are in
the list. How to add one: "Notifications" in the README.
"""

from __future__ import annotations

import ast
import json
import os
import pathlib
import re
import sys

from django.test import SimpleTestCase

from origin.models.chat.unified_models import ActivityType
from origin.models.common.inbox_models import ACTIVITY_INBOX_ITEM_TYPES, ITEM_TYPE_GENOS_DIGEST
from origin.services import email_gating, v3_activity, webpush_gating
from origin.services.app_badge import APP_REQUEST_TYPES
from origin.tests import notification_events  # noqa: F401  (fills EVENTS)
from origin.tests.notification_world import (
    CHAT_NOTE,
    DM,
    EVENTS,
    GROUP,
    MANY,
    MIKAS_MESSAGE,
    MY_NOTE,
    NEW_TASK,
    PROJECT_CHAT,
    TASK,
    TASK_NOTE,
    NotificationWorld,
    fixed,
)

FIXTURES = pathlib.Path(__file__).parent / "fixtures"
LIST = FIXTURES / "notification_cases.json"
TRAFFIC = FIXTURES / "notification_traffic.json"
UPDATE = bool(os.environ.get("UPDATE_NOTIFICATION_CASES"))
HOW = "\nMeant? Change the list, then run this test with UPDATE_NOTIFICATION_CASES=1.\n"

DOCUMENT = json.loads(LIST.read_text())
CASES = {case["id"]: case for case in DOCUMENT["cases"]}
PLACES = DOCUMENT["places"]


def should_show(case: dict, place: str) -> str:
    """What is right for this case and place: `message`, `card`, `notification` or `nothing`."""
    differs = case.get("differs", {}).get(place)
    answer = differs or DOCUMENT["patterns"][case["shows"]][place]
    return answer if isinstance(answer, str) else answer["shows"]


def shows(case: dict, place: str) -> str:
    """What it does today."""
    return case.get("today", {}).get(place) or should_show(case, place)


def email_of(case: dict) -> str | None:
    return case.get("today", {}).get("email", case["email"])


def words(payload: dict) -> dict:
    keys = {"title": "title", "subtitle": "place", "body": "text", "url": "opens"}
    return {new: payload[old] for old, new in keys.items() if payload.get(old)}


def as_lines(traffic: dict) -> str:
    """JSON with one line for each thing that left the server."""

    def compact(value):
        return json.dumps(value, ensure_ascii=False)

    cases = []
    for case_id, out in traffic.items():
        channels = []
        for channel, items in out.items():
            lines = ",".join(f"\n      {compact(item)}" for item in items)
            channels.append(f"    {compact(channel)}: [{lines}{chr(10) + '    ' if items else ''}]")
        cases.append(f"  {compact(case_id)}: {{\n" + ",\n".join(channels) + "\n  }")
    return "{\n" + ",\n".join(cases) + "\n}\n"


ORIGIN = pathlib.Path(webpush_gating.__file__).parents[1]
#: Nobody is told by what is in these.
ELSEWHERE = ("tests", "migrations", "evals", "commands")
TELLS = re.compile(
    r"^(schedule|dispatch)_push_|^_?queue_push$|^send_(web|app)_push$|^enqueue_email_"
)
ROWS = {"Activity", "EmailNotificationEvent", "InboxItems", "InboxItemsSerializer"}
NOT_IN_THE_LIST = {
    "search_engine/agent_views.py:_stream_ndjson()": "The whole answer of the AI: ai_answer_done "
    "and ai_answer_failed start at its last step.",
    "services/huddle_notices.py:_end_ring()": "Replaces the card of a call that is over: "
    "test_huddle_notices.py.",
    "services/huddle_notices.py:_send_ring()": "Also the card of a call that is quiet for the "
    "person: test_huddle_notices.py.",
    "services/webpush_dispatch.py:_show_in_app()": "The Mac app shows a push of its browser: "
    "test_linked_app.py.",
    "services/webpush_dispatch.py:_ring_first()": "The iPhone's own call screen: "
    "test_app_push_ring.py.",
    "views/common/inbox_views.py:InboxItemView.put()": "Marks an item as read or answered.",
}


def places_that_tell() -> list[tuple[str, str, range]]:
    """`("services/pr_needs_you.py", "write_pr_notice()", lines)`: every call that sends a push or an
    email, or files a row of the Activity feed or of the Inbox. A helper of one file (`_notify`)
    that does it is no place of its own: each call of it is one."""

    def called(call: ast.Call) -> str | None:
        fn = call.func
        if isinstance(fn, ast.Name):
            return fn.id
        if not isinstance(fn, ast.Attribute):
            return None
        owner = fn.value.value if isinstance(fn.value, ast.Attribute) else None
        if fn.attr.endswith("create") and isinstance(owner, ast.Name) and owner.id in ROWS:
            return owner.id
        return fn.attr

    def only_reads(call: ast.Call) -> bool:
        return called(call) == "InboxItemsSerializer" and not any(
            word.arg == "data" for word in call.keywords
        )

    def calls(node, name=""):
        for child in ast.iter_child_nodes(node):
            inner = name
            if isinstance(child, (ast.FunctionDef, ast.ClassDef)) and "()" not in name:
                inner = f"{name}.{child.name}".lstrip(".")
                if isinstance(child, ast.FunctionDef):
                    inner += "()"
            if isinstance(child, ast.Call) and name and not only_reads(child):
                yield name, called(child) or "", range(child.lineno, child.end_lineno + 1)
            yield from calls(child, inner)

    found = []
    for file in ORIGIN.rglob("*.py"):
        path = file.relative_to(ORIGIN)
        if set(path.parts) & set(ELSEWHERE):
            continue
        source = file.read_text()
        if not ("push" in source or "enqueue_email" in source or any(r in source for r in ROWS)):
            continue
        all_calls, helpers, seen = list(calls(ast.parse(source))), set(), -1
        while seen != len(helpers):
            seen = len(helpers)
            tell = [
                (name, what, lines)
                for name, what, lines in all_calls
                if (what in ROWS | helpers or TELLS.match(what))
                and f"{path}:{name}" not in NOT_IN_THE_LIST
            ]
            names = {name.removesuffix("()").rpartition(".")[2] for name, _, _ in tell}
            helpers |= {n for n in names if n.startswith("_") and not n.startswith("__")}
        found += [(str(path), name, lines) for name, _, lines in tell]
    return found


#: What a person can mute, and the mutes that name what the events touch.
MUTES = {
    "chat": {
        "muted_chats": [
            {"chat_type": kind, "chat_id": str(chat)}
            for kind, chat in ((1, DM), (2, GROUP), (4, MANY), (3, PROJECT_CHAT))
        ]
    },
    "thread": {
        "muted_targets": [
            {"target_type": "thread", "target_id": str(root)} for root in (MIKAS_MESSAGE, fixed(32))
        ]
    },
    "task": {
        "muted_targets": [
            {"target_type": "task", "target_id": str(task)} for task in (TASK, TASK + 1, NEW_TASK)
        ]
    },
    "note": {
        "muted_targets": [
            {"target_type": "note", "target_id": str(note), "note_type": kind}
            for kind, note in ((1, MY_NOTE), (2, TASK_NOTE), (3, CHAT_NOTE))
        ]
    },
}


class NotificationCaseTests(NotificationWorld):
    maxDiff = None

    def each(self, check):
        """`check(case)` returns what is wrong, or None. All cases are asked before it fails."""
        wrong = {}
        for case_id, case in CASES.items():
            if found := check(case):
                wrong[case_id] = found
        self.assertEqual(wrong, {}, HOW + json.dumps(wrong, indent=1, ensure_ascii=False))

    @staticmethod
    def _note_calls(ran: set):
        """`ran`: the file and line of every call made in `origin`."""

        def note(frame, what, _):
            if what == "call" and (by := frame.f_back):
                file = by.f_code.co_filename
                if file.startswith(str(ORIGIN)):
                    ran.add((file[len(str(ORIGIN)) + 1 :], by.f_lineno))

        return note

    def out(self, case, *, before=(), switch=True, **prefs):
        """What leaves the server for this case. `switch`: the person has its switch on."""
        with self.instead():
            settings = dict(prefs.pop("category_settings", {}))
            if switch and not case.get("on_at_first", True):
                settings.setdefault(case["switch"], True)
            if switch and not case.get("email_at_first", True):
                settings.setdefault(f"email:{case['email']}", True)
            if settings or prefs:
                self.chooses(category_settings=settings, **prefs)
            for step in before:
                step()
            return self.happen(case["id"])

    def test_where_it_shows(self):
        """The card on the computer, the notification on the phone, and the email."""
        traffic, ran = {}, set()

        def check(case):
            out = self.out(case)
            busy = self.out(case, before=[self.works_in_genos])
            other = self.out(case, before=[self.works_in_another_team])
            traffic[case["id"]] = {
                "live": out.live,
                "push": out.push,
                "push_while_in_genos": busy.push,
                "handed_to_mac_app": out.handed,
                "phone": out.phone,
                "email": out.email,
            }
            if other.live != out.live:
                traffic[case["id"]]["live_in_other_team"] = other.live
            said = {"message": m} if (m := case.pop("words", {}).get("message")) else {}
            if out.push or out.phone:
                said["card"] = words(out.push[0]) if out.push else None
                said["phone"] = words(out.phone[0]) if out.phone else None
            if said:
                case["words"] = said
            found = {}
            for place, something, sent in (
                ("closed", "card", out.push),
                ("phone", "notification", out.phone),
                ("phone_while_in_genos", "notification", busy.phone),
                ("phone_while_in_other_team", "notification", other.phone),
            ):
                if len(sent) != (shows(case, place) == something):
                    found[place] = f"list: {shows(case, place)}; sent: {len(sent)}"
            # The page has the live event. Only what the page itself turns into its message comes
            # as a push all the same.
            if case["shows"] != "urgent" and (busy.push or other.push):
                found["card while in Genos"] = busy.push or other.push
            mails = [mail["category"] for mail in out.email]
            if mails != [email_of(case)] * bool(email_of(case)):
                found["email"] = f"list: {email_of(case)}; sent: {mails}"
            return found

        before = json.loads(json.dumps(DOCUMENT))
        sys.setprofile(self._note_calls(ran))
        self.addCleanup(sys.setprofile, None)
        self.each(check)
        sys.setprofile(None)
        self.assertEqual(
            sorted(
                f"{path}:{lines[0]} {name}"
                for path, name, lines in places_that_tell()
                if not any((path, line) in ran for line in lines)
            ),
            [],
            "\nThese tell a person something, and no case makes them do it. Add an event to "
            "notification_events.py and its case to the list.\n",
        )
        if UPDATE:
            LIST.write_text(json.dumps(DOCUMENT, indent=2, ensure_ascii=False) + "\n")
            TRAFFIC.write_text(as_lines(traffic))
            return
        self.assertEqual(DOCUMENT, before, HOW)
        recorded = json.loads(TRAFFIC.read_text())
        self.assertEqual(set(recorded), set(traffic), HOW)
        for case_id, now in traffic.items():
            self.assertEqual(now, recorded[case_id], f"{case_id}{HOW}")

    def test_its_switch_turns_it_off(self):
        def check(case):
            if "switch" not in case:
                return None
            found = {}
            out = self.out(case, switch=False, category_settings={case["switch"]: False})
            if out.push or out.phone:
                found["off"] = out.push or out.phone
            out = self.out(case, switch=False)
            if {bool(out.push), bool(out.phone)} != {case["on_at_first"]}:
                found["at first"] = out.push + out.phone
            if out.email and not case.get("email_at_first", True):
                found["email at first"] = out.email
            if case["email"]:
                off = {f"email:{case['email']}": False}
                if mails := self.out(case, category_settings=off).email:
                    found["email"] = mails
            out = self.out(case, master_enabled=False)
            if out.push or out.phone or out.email:
                found["all off"] = vars(out)
            return found

        self.each(check)

    def test_what_is_muted_is_silent(self):
        def check(case):
            if "switch" not in case:
                return None
            silent = []
            for mute, prefs in MUTES.items():
                out = self.out(case, **prefs)
                if not (out.push or out.phone or out.email):
                    silent.append(mute)
            listed = case.get("today", {}).get("silenced_outside_by", case["silenced_by"])
            if silent != listed:
                return {"list": listed, "now": silent}
            return None

        self.each(check)


class ListTests(SimpleTestCase):
    """The list is whole, and names every kind of notification that Genos knows."""

    def setUp(self):
        self.traffic = json.loads(TRAFFIC.read_text())

    def of(self, channel, key):
        return {item.get(key) for out in self.traffic.values() for item in out[channel]}

    def rows(self, event):
        return [
            item["data"]
            for out in self.traffic.values()
            for item in out["live"]
            if item["event"] == event
        ]

    def test_every_case_has_an_event_and_every_event_a_case(self):
        self.assertEqual(len(CASES), len(DOCUMENT["cases"]), "two cases have the same id")
        self.assertEqual(sorted(CASES), sorted(EVENTS))

    def test_every_nothing_has_its_reason(self):
        for pattern in DOCUMENT["patterns"].values():
            self.assertEqual(set(pattern), set(PLACES))
        for case in CASES.values():
            with self.subTest(case["id"]):
                self.assertIn(case["shows"], DOCUMENT["patterns"])
                self.assertEqual("why" in case, case["shows"] == "nowhere")
                self.assertEqual("switch" in case, case["shows"] != "nowhere")
                self.assertLessEqual(set(case.get("differs", {})), set(PLACES))
                for answer in case.get("differs", {}).values():
                    self.assertTrue(answer["why"])

    def test_what_is_still_wrong_has_its_task(self):
        """A `today` that says the same as the right answer is done: delete it."""
        for case in CASES.values():
            today = dict(case.get("today", {"tracked_by": ["MIP-0"]}))
            with self.subTest(case["id"]):
                tasks = today.pop("tracked_by")
                self.assertTrue(tasks)
                for task in tasks:
                    self.assertRegex(task, r"^MIP-\d+$")
                for what, now in today.items():
                    if what in ("silenced_in_genos_by", "silenced_outside_by"):
                        right = case["silenced_by"]
                    else:
                        right = case["email"] if what == "email" else should_show(case, what)
                    self.assertNotEqual(now, right, what)

    def test_every_category_has_a_case(self):
        pushed = self.of("phone", "category")
        coarse = {"mention_thread": "Pushed as `mention_chat`; the switch is its own."}
        self.assertEqual(set(webpush_gating._PUSH_DEFAULTS) - pushed - set(coarse), set())
        switches = {case.get("switch") for case in CASES.values()}
        self.assertEqual(webpush_gating.MENTION_SWITCHES - switches, set())
        never = {"task_assign": "Emails of a new task go out as `mention_chat`."}
        mailed = {name for name, on in email_gating._EMAIL_DEFAULTS.items() if on}
        self.assertEqual(mailed - self.of("email", "category") - set(never), set())

    def test_every_kind_of_row_has_a_case(self):
        activities = self.rows("activity.created")
        never = {ActivityType.TASK_ASSIGN: "Filed as MENTION (`create_task_assign_activity`)."}
        told = {row["activityType"] for row in activities} | set(never)
        self.assertEqual(set(ActivityType.values) - told, set())
        surfaces = {
            value for name, value in vars(v3_activity).items() if name.startswith("SURFACE_")
        }
        self.assertEqual(surfaces - {row["surfaceType"] for row in activities}, set())
        retired = {ITEM_TYPE_GENOS_DIGEST}
        items = {i["itemType"] for row in self.rows("inbox.changed") for i in row["items"]}
        known = set(APP_REQUEST_TYPES) | ACTIVITY_INBOX_ITEM_TYPES
        self.assertEqual(known - items - retired, set())
