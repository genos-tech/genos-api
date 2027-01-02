"""What happens in each notification case (MIP-4125): `EVENTS[case id]`, run by `NotificationWorld`.

The name of a case is `<what>.<who did it>`: `person` (Aoi), `self` (Mika, the reader, by hand),
`own_app` (Claude, writing under Mika's account) or `genos` (Genos itself, or a rule).
"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest import mock

from django.utils import timezone

from origin.middleware.current_user import acting_as
from origin.models.chat.todo_models import ToDoGroup, ToDoItem, ToDoItemReminder
from origin.models.chat.unified_models import Flag, MessageReminder
from origin.models.common.api_key_models import ApiKey
from origin.models.common.inbox_models import InboxItems
from origin.models.common.team_models import ExternalGrant, TeamConnection, TeamMembers
from origin.models.common.trial_models import CoreTrial
from origin.models.note.task_note_models import TaskNoteMaster
from origin.models.skills.skill_models import Skill, SkillRunLog
from origin.models.task.repeat_models import TaskRepeat
from origin.models.task.task_models import TaskMaster
from origin.models.task.task_reminder_models import TaskReminder
from origin.search_engine import agent_views
from origin.search_engine.agent.tools.add_comment import ADD_COMMENT
from origin.search_engine.agent.tools.create_task import CREATE_TASK
from origin.search_engine.agent.tools.update_comment import UPDATE_COMMENT
from origin.search_engine.agent.tools.update_note import UPDATE_NOTE
from origin.search_engine.agent.tools.update_task import UPDATE_TASK
from origin.search_engine.models import AgentSession
from origin.services import (
    ai_app_switches,
    content_reports,
    cross_team_notices,
    first_month_trial_notices,
    mcp_notice,
    message_reminders,
    ownership_claim,
    pr_needs_you,
    schedule_delivery,
    task_reminders,
    task_repeats,
    todo_reminders,
)
from origin.services.note_comment_notify import notify_note_comment
from origin.services.skills import notices as skill_notices
from origin.services.task_assignment_notice import notify_milestone_assigned, notify_task_assigned
from origin.tests.notification_world import (
    CHAT_NOTE,
    CLAUDE,
    GROUP,
    MIKA,
    MIKAS_MESSAGE,
    MIKAS_PROJECT,
    MY_NOTE,
    OTHER_TEAM,
    PROJECT,
    TASK,
    TASK_NOTE,
    TEAM,
    event,
    fixed,
    later,
    mention,
    paragraph,
    text,
)

LOOK = text("Can you look at this?")
TO_MIKA = "[@Mika](user:00000000-0000-4000-8000-000000000001)"

TASK_META = {"taskId": TASK, "projectId": PROJECT, "displayId": "WEB-7"}
MY_NOTE_META = {"noteId": MY_NOTE, "noteType": 1, "noteTitle": "Ideas for spring"}
TASK_NOTE_META = {**TASK_META, "noteId": TASK_NOTE, "noteType": 2, "noteTitle": "Login plan"}
CHAT_NOTE_META = {
    "noteId": CHAT_NOTE,
    "noteType": 3,
    "noteTitle": "Colours",
    "chatType": 2,
    "chatId": str(GROUP),
    "threadId": 0,
}
SURFACES = {
    "task_body": (5, TASK_META),
    "my_note": (6, MY_NOTE_META),
    "task_note": (7, TASK_NOTE_META),
    "chat_note": (8, CHAT_NOTE_META),
}


# ── mentions ─────────────────────────────────────────────────────────────────────────────


@event("chat_mention.person")
def _(w):
    w.says(w.aoi, w.group, mention(w.mika), LOOK)


@event("chat_mention.self")
def _(w):
    w.says(w.mika, w.group, mention(w.mika), LOOK)


@event("chat_mention.own_app")
def _(w):
    w.app_sends(w.group, mention(w.mika), LOOK)


@event("thread_mention.person")
def _(w):
    w.says(w.aoi, w.group, mention(w.mika), LOOK, parent_id=str(MIKAS_MESSAGE))


@event("project_chat_mention.person")
def _(w):
    w.says(w.aoi, w.project_chat, mention(w.mika), LOOK)


@event("project_thread_mention.person")
def _(w):
    w.says(w.aoi, w.project_chat, mention(w.mika), LOOK, parent_id=str(w.card.id))


@event("task_comment_mention.person")
def _(w):
    w.comments(w.aoi, mention(w.mika), LOOK)


@event("task_comment_mention.self")
def _(w):
    w.comments(w.mika, mention(w.mika), LOOK)


@event("task_comment_mention.own_app")
def _(w):
    w.app_writes(ADD_COMMENT, task_id=TASK, body_text=f"{TO_MIKA} Can you look at this?")


def _adds_mention(w, by):
    w.quietly(lambda: w.comments(by, LOOK))
    w.app_writes(
        UPDATE_COMMENT,
        by=by,
        task_id=TASK,
        comment_id=1,
        body_text=f"{TO_MIKA} Can you look at this?",
    )


@event("task_comment_edited_mention.person")
def _(w):
    _adds_mention(w, w.aoi)


@event("task_comment_edited_mention.own_app")
def _(w):
    _adds_mention(w, w.mika)


def _surface_events(place):
    surface_type, meta = SURFACES[place]

    @event(f"{place}_mention.person")
    def _(w):
        w.surface(w.aoi, surface_type, meta)

    @event(f"{place}_comment_mention.person")
    def _(w):
        w.surface(w.aoi, surface_type, meta, comment=True)

    @event(f"{place}_mention.self")
    def _(w):
        w.surface(w.mika, surface_type, meta)

    @event(f"{place}_comment.person")
    def _(w):
        w.surface(w.aoi, surface_type, meta, only_comment=True)


for _place in SURFACES:
    _surface_events(_place)


@event("task_body_mention.own_app")
def _(w):
    w.app_writes(UPDATE_TASK, task_id=TASK, content_text=f"{TO_MIKA} Can you look at this?")


@event("task_note_mention.own_app")
def _(w):
    w.app_writes(UPDATE_NOTE, note_type="task", note_id=TASK_NOTE, content_text=f"{TO_MIKA} look")


# ── comments, replies, reactions, messages ───────────────────────────────────────────────


@event("task_comment.person")
def _(w):
    w.comments(w.aoi, LOOK)


@event("task_comment.self")
def _(w):
    w.comments(w.mika, LOOK)


@event("task_comment.own_app")
def _(w):
    w.app_writes(ADD_COMMENT, task_id=TASK, body_text="Can you look at this?")


@event("note_comment.own_app")
def _(w):
    note = TaskNoteMaster.objects.get(pk=TASK_NOTE)
    with acting_as(w.mika, CLAUDE):
        notify_note_comment(
            note, note_type=2, actor_id=str(MIKA), comment_id="c1", text="Looks good"
        )


@event("thread_reply.person")
def _(w):
    w.says(w.aoi, w.group, LOOK, parent_id=str(MIKAS_MESSAGE))


@event("thread_reply_also_in_chat.person")
def _(w):
    w.says(w.aoi, w.group, LOOK, parent_id=str(MIKAS_MESSAGE), also_in_channel=True)


@event("thread_reply.self")
def _(w):
    w.says(w.mika, w.group, LOOK, parent_id=str(MIKAS_MESSAGE))


@event("message_in_direct_chat.person")
def _(w):
    w.says(w.aoi, w.dm, LOOK)


@event("message_in_group.person")
def _(w):
    w.says(w.aoi, w.group, LOOK)


@event("message_in_multi_person_chat.person")
def _(w):
    w.says(w.aoi, w.many, LOOK)


@event("message_in_project_chat.person")
def _(w):
    w.says(w.aoi, w.project_chat, LOOK)


@event("message.self")
def _(w):
    w.says(w.mika, w.group, LOOK)


@event("message.own_app")
def _(w):
    w.app_sends(w.group, LOOK)


@event("message.genos")
def _(w):
    alone = w.new_chat(fixed(26), 2, "My reports", w.mika)
    schedule_delivery.deliver_to_chat(w.schedule(channel=alone), REPORT)


@event("message_cost.genos")
def _(w):
    alone = w.new_chat(fixed(26), 2, "My reports", w.mika)
    cost = {"credits_milli": 3000, "metered": True}
    with mock.patch.object(schedule_delivery, "_ai_part", return_value=(cost, "")):
        schedule_delivery.deliver_to_chat(w.schedule(channel=alone), REPORT)


@event("reaction.person")
def _(w):
    w.relay(
        w.as_(w.aoi).post(
            f"/api/v3/messages/{MIKAS_MESSAGE}/reactions/", {"emoji": "👍"}, format="json"
        )
    )


@event("reaction.self")
def _(w):
    w.relay(
        w.as_(w.mika).post(
            f"/api/v3/messages/{MIKAS_MESSAGE}/reactions/", {"emoji": "👍"}, format="json"
        )
    )


@event("task_comment_reaction.person")
def _(w):
    w.quietly(lambda: w.comments(w.mika, LOOK))
    w.relay(
        w.as_(w.aoi).post(
            "/api/v2/task/comment/reaction/",
            {"task_id": TASK, "comment_id": 1, "reaction_emoji": "👍"},
            format="json",
        )
    )


# ── tasks ────────────────────────────────────────────────────────────────────────────────


@event("task_closed.person")
def _(w):
    w.closes(w.aoi)


@event("task_closed.self")
def _(w):
    w.closes(w.mika)


@event("task_closed.own_app")
def _(w):
    w.app_writes(UPDATE_TASK, task_id=TASK, status="Closed")


@event("task_closed.genos")
def _(w):
    w.closes(None)


def _assigned(w, actor):
    notify_task_assigned(w.task, actor_id=str(actor.id), previous_assignee_id=str(w.aoi.id))


@event("task_assigned.person")
def _(w):
    _assigned(w, w.aoi)


@event("task_assigned.self")
def _(w):
    _assigned(w, w.mika)


@event("task_assigned.own_app")
def _(w):
    w.quietly(lambda: w.gives_task_to(w.aoi))
    w.app_writes(UPDATE_TASK, task_id=TASK, assignee_id=str(MIKA))


@event("task_moved.genos")
def _(w):
    from origin.services.task_assignment_notice import notify_task_moved_by_rule

    notify_task_moved_by_rule(w.task, actor_id=str(w.aoi.id))


@event("milestone_assigned.person")
def _(w):
    milestone = w.milestone()
    notify_milestone_assigned(milestone, actor_id=str(w.aoi.id), added_user_ids=[str(MIKA)])


@event("new_task.person")
def _(w):
    w.app_writes(
        CREATE_TASK, by=w.aoi, project_id=PROJECT, title="Write the text", assignee_id=str(MIKA)
    )


@event("new_task.self")
def _(w):
    w.says(
        w.mika,
        w.project_chat,
        mention(w.mika),
        text("Write the text"),
        metadata={"taskId": w.new_task(), "taskStatus": "Open"},
    )


@event("new_task.own_app")
def _(w):
    w.app_writes(CREATE_TASK, project_id=PROJECT, title="Write the text", assignee_id=str(MIKA))


# ── what the person's own AI app did (one switch for each action) ─────────────────────────


def _item(kind, verb):
    """What the notice is about, made by the same code as in production."""
    note = {"note_id": MY_NOTE, "note_type": "personal", "title": "Ideas for spring"}
    todo = {"kind": "todo", "id": 900601, "title": "Call the printer", "url": "/workspace/todo"}
    make = {
        "note": lambda: mcp_notice._note_item(note, {}),
        "todo": lambda: todo,
        "project": lambda: mcp_notice._project_item(PROJECT),
        "milestone": lambda: mcp_notice._milestone_item(
            {"project_id": PROJECT, "milestone_id": 900401, "task_id": 900102, "title": "Launch"}
        ),
    }.get(kind, lambda: mcp_notice._task_item(TASK))
    item = make()
    return item | {"url": ""} if verb == "deleted" and kind in ("note", "milestone") else item


def _connection_of_claude(w):
    return SimpleNamespace(
        kind="oauth",
        id="c1",
        label="Claude Code",
        user=w.mika,
        pinned_team_id=None,
        default_team_id=TEAM,
        via=lambda: CLAUDE,
    )


def _app_did(w, notice):
    """The app did something with a tool: what `views/public/mcp/views.py` calls after it."""
    with mock.patch.object(mcp_notice, "build_notice", return_value=notice):
        mcp_notice.notify_owner(
            user=w.mika,
            team_id=str(TEAM),
            credential=_connection_of_claude(w),
            tool_name="tool",
            args={},
            payload={},
        )


def _action_event(verb, kind, switch):
    @event(f"{switch}.own_app")
    def _(w):
        app = _connection_of_claude(w)
        if verb == "refused":
            notice = mcp_notice.refusal_burst_notice(25, 60)
        elif verb == "connected":
            notice = mcp_notice.connected_notice(app, action="connected")
        else:
            _app_did(w, mcp_notice.Notice(verb, kind, 1, [_item(kind, verb)]))
            return
        mcp_notice.notify_credential_event(credential=app, notice=notice, tool_name="tool")


for (_verb, _kind), _switch in ai_app_switches.ACTIONS.items():
    _action_event(_verb, _kind, _switch)


@event("ai_app_many_at_once.own_app")
def _(w):
    _app_did(w, mcp_notice.Notice("created", "task", 12, [_item("task", "created")]))


@event("ai_app_plan_many_at_once.own_app")
def _(w):
    # One milestone to read, twelve tasks and it to count: over ten.
    item = _item("milestone", "created")
    notice = mcp_notice.Notice("created", "milestone", 1, [item], task_count=12, changed=13)
    _app_did(w, notice)


@event("api_key_leaked.genos")
def _(w):
    key = ApiKey.objects.create(
        user=w.mika, team=w.team, name="My script", key_hash="x" * 64, prefix="gk_abc", scope="read"
    )
    mcp_notice.notify_key_leaked(key)


@event("ai_answer_done.genos")
def _(w):
    agent_views._push_run_complete(_run(), failed=False)


@event("ai_answer_failed.genos")
def _(w):
    agent_views._push_run_complete(_run(), failed=True)


def _run():
    return SimpleNamespace(
        run_id=fixed(41),
        user_id=str(MIKA),
        team_id=str(TEAM),
        query="What is late?",
        started_at=timezone.now() - timedelta(minutes=2),
        session=AgentSession(session_id=fixed(42)),
    )


# ── huddles ──────────────────────────────────────────────────────────────────────────────


@event("huddle_call.person")
def _(w):
    w.enter(w.aoi, w.dm)


@event("huddle_call.self")
def _(w):
    w.enter(w.mika, w.dm)


@event("huddle_missed.person")
def _(w):
    row = w.quietly(lambda: w.enter(w.aoi, w.dm))
    w.leave(row)


@event("huddle_started.person")
def _(w):
    w.enter(w.aoi, w.group)


@event("huddle_rung_in.person")
def _(w):
    row = w.quietly(lambda: w.enter(w.aoi, w.group))
    answer = w.as_(w.aoi).post(
        f"/api/v3/huddles/{row.huddle_id}/ring/", {"userId": str(MIKA)}, format="json"
    )
    w.assertLess(answer.status_code, 300, answer.content)


# ── the Inbox: requests ──────────────────────────────────────────────────────────────────


def _asks(w, path, optionals, words="asks to join", by=None):
    answer = w.as_(by or w.aoi).post(
        f"/api/v2/inbox/{path}/",
        {
            "team_id": str(TEAM),
            "item_body": paragraph(mention(by or w.aoi), text(words)),
            "item_optionals": optionals,
        },
        format="json",
    )
    w.assertEqual(answer.status_code, 201, answer.content)


@event("join_team_request.person")
def _(w):
    from origin.services.team_join_request import ask_to_join

    ask_to_join(w.team, w.person(fixed(4), "Sora"))


@event("join_team_request_older_app.person")
def _(w):
    _asks(w, "joinTeamRequest", {}, by=w.person(fixed(4), "Sora"))


@event("join_team_request_sent.self")
def _(w):
    from origin.services.team_join_request import ask_to_join

    ask_to_join(w.new_team(OTHER_TEAM, "Garden club", w.aoi), w.mika)


@event("join_project_request.person")
def _(w):
    w.new_project(MIKAS_PROJECT, "Garden", "GAR", w.mika)
    _asks(w, "joinProjectRequest", {"project_id": MIKAS_PROJECT}, by=w.ren)


@event("join_group_request.person")
def _(w):
    chat = w.new_chat(fixed(25), 2, "Lunch", w.mika)
    _asks(w, "joinGMRequest", {"gm_id": str(chat.id), "gm_name": "Lunch"}, by=w.ren)


@event("note_access_request.person")
def _(w):
    answer = w.as_(w.ren).post(
        "/api/v2/inbox/noteAccessRequest/",
        {"team_id": str(TEAM), "note_type": 1, "note_id": MY_NOTE},
        format="json",
    )
    w.assertEqual(answer.status_code, 201, answer.content)


@event("ownership_claim.person")
def _(w):
    TeamMembers.objects.filter(team=w.team, attendee=w.aoi).update(member_role="editor")
    answer = w.as_(w.aoi).post(
        "/api/v2/team/ownership-claim/request/", {"team_id": str(TEAM)}, format="json"
    )
    w.assertEqual(answer.status_code, 201, answer.content)


def _claim(w, owner, editor):
    """`editor` asked long ago for the ownership of the team of `owner`."""
    w.team.owner = owner
    w.team.save(update_fields=["owner"])
    for person, role in ((owner, "owner"), (editor, "editor")):
        TeamMembers.objects.filter(team=w.team, attendee=person).update(member_role=role)
    asked = timezone.now() - timedelta(days=90)
    item = InboxItems.objects.create(
        team=w.team,
        sender=editor,
        receiver=owner,
        item_type=ownership_claim.ITEM_TYPE_OWNERSHIP_CLAIM,
        item_body=[],
        item_optionals=ownership_claim.claim_optionals(
            team_name=w.team.team_name, owner_id=owner.pk, deadline=asked + timedelta(days=30)
        ),
        request_status="pending",
    )
    InboxItems.objects.filter(pk=item.pk).update(ts_created_at=asked)
    return item


def _answer_the_claim(w, decision):
    item = _claim(w, owner=w.aoi, editor=w.mika)
    answer = w.as_(w.aoi).post(
        "/api/v2/team/ownership-claim/respond/",
        {"item_id": item.pk, "decision": decision},
        format="json",
    )
    w.assertEqual(answer.status_code, 200, answer.content)


@event("ownership_given.person")
def _(w):
    _answer_the_claim(w, "approve")


@event("ownership_declined.person")
def _(w):
    _answer_the_claim(w, "reject")


@event("ownership_taken.person")
def _(w):
    item = _claim(w, owner=w.mika, editor=w.aoi)
    answer = w.as_(w.aoi).post(
        "/api/v2/team/ownership-claim/finalize/", {"item_id": item.pk}, format="json"
    )
    w.assertEqual(answer.status_code, 200, answer.content)


@event("team_connection_request.person")
def _(w):
    other = w.new_team(OTHER_TEAM, "Garden club", w.ren)
    answer = w.as_(w.ren).post(
        "/api/v2/team/connection/",
        {"team_id": str(other.team_id), "target_team_id": str(TEAM)},
        format="json",
    )
    w.assertEqual(answer.status_code, 201, answer.content)


def _connection(w, asked_by):
    other = w.new_team(OTHER_TEAM, "Garden club", w.ren)
    return TeamConnection.objects.create(
        team_lo_id=TEAM,
        team_hi_id=other.team_id,
        requested_by_team_id=TEAM if asked_by == "us" else other.team_id,
        requested_by=w.mika if asked_by == "us" else w.ren,
        status="active",
    )


@event("team_share_offer.person")
def _(w):
    connection = _connection(w, "them")
    grant = ExternalGrant.objects.create(
        connection=connection,
        owner_team_id=OTHER_TEAM,
        guest_team_id=TEAM,
        object_type="gm",
        object_id=str(w.group.id),
    )
    cross_team_notices.notify_share_offer(grant, w.ren)


@event("content_report.person")
def _(w):
    content_reports.send_report(
        w.aoi,
        item={"kind": "message", "messageId": str(w.message_by(w.ren).id)},
        reason="spam",
    )


# ── the Inbox: news ──────────────────────────────────────────────────────────────────────


@event("request_approved.person")
def _(w):
    from origin.services.request_notices import tell_approved

    tell_approved(w.request_of_mika(), w.aoi, "Website", {"project_id": PROJECT})


@event("request_declined.person")
def _(w):
    from origin.services.request_notices import tell_rejected

    tell_rejected(w.request_of_mika(), w.aoi)


@event("inbox_line.person")
def _(w):
    answer = w.as_(w.aoi).post(
        "/api/v2/inbox/",
        {
            "team_id": str(TEAM),
            "receiver_id": str(MIKA),
            "item_type": 0,
            "item_body": paragraph(mention(w.aoi), text("added you to the group chat Design")),
        },
        format="json",
    )
    w.assertEqual(answer.status_code, 201, answer.content)


@event("team_connection_answer.person")
def _(w):
    cross_team_notices.notify_connection_answer(_connection(w, "us"), w.ren, True)


@event("team_share_answer.person")
def _(w):
    grant = ExternalGrant.objects.create(
        connection=_connection(w, "us"),
        owner_team_id=TEAM,
        guest_team_id=OTHER_TEAM,
        object_type="gm",
        object_id=str(GROUP),
    )
    cross_team_notices.notify_share_answer(grant, w.ren, True)


@event("content_report_result.genos")
def _(w):
    from origin.services.report_notices import tell_reporter

    tell_reporter(w.report(by=w.mika, about=w.ren, outcome="kept"))


@event("content_deleted.genos")
def _(w):
    from origin.services.report_notices import tell_author

    tell_author(w.report(by=w.aoi, about=w.mika, outcome="item_deleted"), by_support=False)


@event("trial_ends.genos")
def _(w):
    now = timezone.now()
    trial = CoreTrial.objects.create(
        user=w.mika, started_at=now - timedelta(days=26), ends_at=now + timedelta(days=4)
    )
    w.assertIsNone(first_month_trial_notices.fire(trial, now=now))


@event("pull_request_needs_you.genos")
def _(w):
    w.assertTrue(
        pr_needs_you.write_pr_notice(
            w.task,
            receiver=w.mika,
            key="genos-pr-ci:x:1",
            markdown="The checks of the pull request failed.",
            title="CI failed",
            text="web #12: the checks failed ({display_id}).",
            kind="pr_ci_failed",
            pr_url="https://github.com/acme/web/pull/12",
            pr_label="web #12",
        )
    )


def _skill(w, owner):
    return Skill.objects.create(
        team=w.team, owner=owner, slug="weekly", title="Weekly plan", visibility="public"
    )


@event("skill_review.genos")
def _(w):
    skill_notices.notify_author(_skill(w, w.mika), skill_notices.TAKEN_DOWN)


@event("skill_harmful.genos")
def _(w):
    skill = _skill(w, w.aoi)
    SkillRunLog.objects.create(skill=skill, user=w.mika, version_no=1, surface="mcp")
    skill_notices.notify_users_of_harmful(skill)


@event("repeating_task_stopped.genos")
def _(w):
    rule = TaskRepeat(pk=1, owner=w.mika, project=w.project)
    task_repeats._tell_owner(rule, next(iter(task_repeats._NOTICES["en"])), w.task)


def _repeats(w, owner):
    """The task has a rule: a new one is made each day, for the same person."""
    TaskMaster.objects.filter(pk=TASK).update(reporter=owner)
    rule = w.quietly(lambda: task_repeats.set_rule(TASK, owner, {"frequency": "daily"}))
    made = task_repeats.run_due(now=task_repeats.made_at(rule, rule.next_date))
    w.assertEqual(made.created, 1, made)


@event("repeating_task_made.self")
def _(w):
    _repeats(w, w.mika)


@event("repeating_task_made.person")
def _(w):
    _repeats(w, w.aoi)


REPORT = {
    "title": "Your day",
    "summary": "Two tasks are late.",
    "sections": [{"heading": "Late", "items": [{"text": "Fix the login page"}]}],
}


@event("scheduled_report.genos")
def _(w):
    schedule_delivery.deliver(w.schedule(push=True), REPORT, run_at=timezone.now())


@event("scheduled_report_without_notice.genos")
def _(w):
    schedule_delivery.deliver(w.schedule(push=False), REPORT, run_at=timezone.now())


@event("scheduled_report_run_now.self")
def _(w):
    schedule_delivery.deliver(w.schedule(push=True), REPORT)


# ── reminders ────────────────────────────────────────────────────────────────────────────


@event("message_reminder.self")
def _(w):
    message = w.message_by(w.aoi)
    Flag.objects.create(user=w.mika, message=message)
    row = MessageReminder.objects.create(user=w.mika, message=message, remind_at=later(seconds=-5))
    w.assertTrue(message_reminders.fire(row))


@event("todo_reminder.self")
def _(w):
    group = ToDoGroup.objects.create(team=w.team, user=w.mika, local_date=timezone.localdate())
    item = ToDoItem.objects.create(item_id=900601, group=group, title="Call the printer")
    row = ToDoItemReminder.objects.create(item=item, remind_at=later(seconds=-5))
    w.assertTrue(todo_reminders.fire(row))


@event("task_reminder.self")
def _(w):
    row = TaskReminder.objects.create(user=w.mika, task=w.task, remind_at=later(seconds=-5))
    w.assertTrue(task_reminders.fire(row))
