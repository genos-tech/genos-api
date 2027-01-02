"""Report content or a person, block a person, a team's allowed words, and the check of a text
before it is sent (MIP-3627, MIP-3630).

    POST   /api/v3/reports/                              report something you can open
    GET    /api/v3/reports/?status=&teamId=&queue=&before=   the reports you may answer; `queue`
                                                         ("team" or "support") for one list of them;
                                                         "support" also says `isSupport`
    GET    /api/v3/reports/{id}/                         one of them, with the copied item
    POST   /api/v3/reports/{id}/answer/                  close it: {"outcome": "kept" | "handled"}
    POST   /api/v3/reports/{id}/delete-item/             delete the reported item and close it:
                                                         {"tellAuthor": false} not to tell its author
    GET    /api/v3/blocks/                               the people you blocked
    POST   /api/v3/blocks/                               block a person: {"userId"}
    DELETE /api/v3/blocks/{user_id}/                     unblock
    GET    /api/v3/teams/{team_id}/allowed-words/        a team's allowed words (owner, editors)
    POST   /api/v3/teams/{team_id}/allowed-words/        allow one: {"word"}
    DELETE /api/v3/teams/{team_id}/allowed-words/{id}/   take one back
    POST   /api/v3/text-check/                           may this be sent: {"teamId", "body"}; for a
                                                         comment in a note or a task's text, which
                                                         the app writes without this server

Every route answers 404 while `REPORT_AND_BLOCK_ENABLED` is off. Signed-in people only: an API key
or a connected AI app cannot use them. The rules are in the services; a refusal is a sentence with a
`code`.
"""

from __future__ import annotations

import json
from typing import Any

from rest_framework import status
from rest_framework.exceptions import NotFound as RouteNotFound
from rest_framework.response import Response

from origin.models.common.content_report_models import (
    ContentReport,
    ContentReportText,
    ReportAudience,
    ReportStatus,
)
from origin.services import allowed_words, content_filter, content_reports, user_blocks
from origin.services.external_grants import host_team_ids_for_user
from origin.services.report_and_block import NotFound, Refused, enabled
from origin.services.reported_item_delete import can_delete
from origin.services.reported_items import item_ids
from origin.services.session_auth import SessionJWTAuthentication
from origin.services.throttles import WindowRateThrottle, with_defaults
from origin.views.common.base_auth_api_view import AuthenticatedAPIView
from origin.views.common.object_body import TEXT_PARSERS
from origin.views.utils.request_validators import as_uuid
from origin.views.utils.scope_guards import is_guest, is_team_member

PAGE_SIZE = content_reports.PAGE_SIZE


class ReportAndBlockThrottle(WindowRateThrottle):
    """A brake on scripts. The limits of the feature are counted in the database."""

    scope = "report_and_block"
    rate = "60/min"
    methods = frozenset({"POST", "DELETE"})


class _Base(AuthenticatedAPIView):
    authentication_classes = [SessionJWTAuthentication]
    throttle_classes = with_defaults(ReportAndBlockThrottle)
    parser_classes = TEXT_PARSERS  # the note and a word are stored as typed

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if not enabled():
            raise RouteNotFound()

    def handle_exception(self, exc):
        if isinstance(exc, Refused):
            body = {"error": str(exc), **({"code": exc.code} if exc.code else {})}
            return Response(body, status=exc.status)
        return super().handle_exception(exc)

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "no-store"
        return response


def _iso(value) -> str | None:
    return value.isoformat() if value else None


def _person(user) -> dict[str, Any] | None:
    if user is None:
        return None
    return {
        "id": str(user.pk),
        "name": user.username or "",
        "avatarImgPath": user.profile_image_file_name or "",
        "isDeleted": user.is_deleted,
    }


def _status_code(created: bool) -> int:
    return status.HTTP_201_CREATED if created else status.HTTP_200_OK


# ── reports ──────────────────────────────────────────────────────────────────────────────────────


def _report_row(report: ContentReport) -> dict[str, Any]:
    """A report for the people who answer it, without its private words."""
    return {
        "id": str(report.pk),
        "item": item_ids(report.kind, report.item_key),
        "reason": report.reason,
        "team": (
            {"id": str(report.team_id), "name": report.team.team_name} if report.team_id else None
        ),
        "goesTo": report.audience,
        "escalatedAt": _iso(report.escalated_at),
        "status": report.status,
        "outcome": report.outcome or None,
        "createdAt": _iso(report.created_at),
        "answeredAt": _iso(report.answered_at),
        "answeredBy": _person(report.answered_by),
        "reporter": _person(report.reporter),
        "reportedPerson": _person(report.reported_user),
    }


def _report_detail(report: ContentReport) -> dict[str, Any]:
    try:
        words = report.text
    except ContentReportText.DoesNotExist:  # removed some time after the answer
        words = None
    return {
        **_report_row(report),
        # Whether `delete-item` takes this report now.
        "canDeleteItem": report.status == ReportStatus.OPEN and can_delete(report),
        "note": words.note if words else None,
        "copy": json.loads(words.item_copy) if words and words.item_copy else None,
    }


class ReportsView(_Base):
    def get(self, request):
        wanted = request.query_params.get("status", ReportStatus.OPEN)
        if wanted not in ReportStatus.values:
            raise Refused(f"`status` must be one of: {', '.join(ReportStatus.values)}.")
        readable = content_reports.readable_reports(request.user)
        queue = request.query_params.get("queue")
        if queue is not None and queue not in ReportAudience.values:
            raise Refused(f"`queue` must be one of: {', '.join(ReportAudience.values)}.")
        reports = content_reports.in_queue(request.user, queue) if queue else readable
        reports = reports.filter(status=wanted)
        wanted_team = request.query_params.get("teamId")
        if wanted_team is not None:
            team_id = as_uuid(wanted_team)
            if team_id is None:
                raise Refused("`teamId` is not an id.")
            reports = reports.filter(team_id=team_id)
        before = request.query_params.get("before")
        if before is not None:
            # Not looked up in `reports`: it may have been answered since the page was read.
            last = readable.filter(pk=as_uuid(before)).first()
            if last is None:
                raise Refused("`before` is not a report you can read.")
            reports = reports.filter(created_at__lte=last.created_at).exclude(
                created_at=last.created_at, pk__gte=last.pk
            )
        page = list(
            reports.select_related("team", "reporter", "reported_user", "answered_by").order_by(
                "-created_at", "-pk"
            )[: PAGE_SIZE + 1]
        )
        shown = page[:PAGE_SIZE]
        answer = {
            "reports": [_report_row(r) for r in shown],
            "nextBefore": str(shown[-1].pk) if len(page) > PAGE_SIZE else None,
        }
        # So that only the app of somebody in support looks again while it is open (MIP-4301).
        if queue == ReportAudience.SUPPORT:
            answer["isSupport"] = content_reports.is_support(request.user)
        return Response(answer)

    def post(self, request):
        data = request.data
        to_support = data.get("toSupport", False)
        if not isinstance(to_support, bool):
            raise Refused("`toSupport` must be true or false.")
        report, created = content_reports.send_report(
            request.user,
            item=data.get("item"),
            reason=data.get("reason"),
            note=data.get("note"),
            to_support=to_support,
        )
        return Response(
            {
                "report": {
                    "id": str(report.pk),
                    "goesTo": (
                        ReportAudience.SUPPORT
                        if content_reports.goes_to_support(report)
                        else ReportAudience.TEAM
                    ),
                    "status": report.status,
                    "createdAt": _iso(report.created_at),
                }
            },
            status=_status_code(created),
        )


class ReportView(_Base):
    def get(self, request, report_id):
        report = content_reports.get_report(request.user, report_id)
        return Response({"report": _report_detail(report)})


class ReportAnswerView(_Base):
    def post(self, request, report_id):
        report = content_reports.answer(request.user, report_id, request.data.get("outcome"))
        return Response({"report": _report_detail(report)})


class ReportDeleteItemView(_Base):
    def post(self, request, report_id):
        report = content_reports.delete_item(
            request.user, report_id, tell_author=request.data.get("tellAuthor", True)
        )
        return Response({"report": _report_detail(report)})


# ── blocks ───────────────────────────────────────────────────────────────────────────────────────


def _block_row(row) -> dict[str, Any]:
    return {"person": _person(row.blocked), "blockedAt": _iso(row.created_at)}


class BlocksView(_Base):
    def get(self, request):
        return Response({"blocks": [_block_row(b) for b in user_blocks.list_blocks(request.user)]})

    def post(self, request):
        person_id = as_uuid(request.data.get("userId"))
        if person_id is None:
            raise NotFound
        row, created = user_blocks.block(request.user, person_id)
        return Response({"block": _block_row(row)}, status=_status_code(created))


class BlockView(_Base):
    def delete(self, request, user_id):
        user_blocks.unblock(request.user, user_id)
        return Response(status=status.HTTP_204_NO_CONTENT)


# ── a team's allowed words ───────────────────────────────────────────────────────────────────────


def _word_row(row) -> dict[str, Any]:
    return {"id": row.pk, "word": row.word, "addedAt": _iso(row.created_at)}


class AllowedWordsView(_Base):
    def get(self, request, team_id):
        team = allowed_words.managed_team(request.user, team_id)
        return Response({"words": [_word_row(w) for w in allowed_words.list_words(team)]})

    def post(self, request, team_id):
        team = allowed_words.managed_team(request.user, team_id)
        row, created = allowed_words.add_word(request.user, team, request.data.get("word"))
        return Response({"word": _word_row(row)}, status=_status_code(created))


class AllowedWordView(_Base):
    def delete(self, request, team_id, word_id):
        allowed_words.remove_word(allowed_words.managed_team(request.user, team_id), word_id)
        return Response(status=status.HTTP_204_NO_CONTENT)


# ── the check before sending ─────────────────────────────────────────────────────────────────────


class TextCheckThrottle(WindowRateThrottle):
    """Above what a person writing comments needs: refused here, a comment cannot be sent."""

    scope = "text_check"
    rate = "120/min"
    methods = frozenset({"POST"})


def _takes_part_in(user, team_id) -> bool:
    return (
        is_team_member(team_id, user.pk)
        or is_guest(team_id, user.pk)
        or str(team_id) in host_team_ids_for_user(user.pk)
    )


class TextCheckView(_Base):
    """The check a chat message gets, for a comment in a note or a task's text: the app writes those
    into the shared document itself, so it asks here first. Nothing is stored.

    Anyone signed in may ask. The words a team allows count only for people who take part in it, so
    the answer tells nobody else what they are."""

    throttle_classes = with_defaults(TextCheckThrottle)
    MAX_CHARS = 200_000  # one comment, with its formatting

    def post(self, request):
        team_id = as_uuid(request.data.get("teamId"))
        if team_id is None:
            raise Refused("`teamId` is not an id.")
        body = request.data.get("body")
        if len(json.dumps(body)) > self.MAX_CHARS:
            raise Refused("The text is too long for one comment.", status=413, code="too_long")
        refusal = content_filter.check_text(
            body,
            team_id=lambda: team_id if _takes_part_in(request.user, team_id) else None,
        )
        if refusal:
            return Response(refusal.payload, status=content_filter.REFUSED_STATUS)
        return Response({"ok": True})
