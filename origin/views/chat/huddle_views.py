"""Huddles: calls inside a chat (MIP-3530).

    POST /api/v3/channels/{id}/huddle/join/   a token for the chat's huddle; starts one if none runs
    GET  /api/v3/huddles/live/                the huddles running in my chats, and missed ones
    POST /api/v3/huddles/{id}/dismiss/        "Not now" to a ringing one, or closes its notice
    POST /api/v3/huddles/{id}/stay/           "Stay": alone in a call, the time until it ends restarts
    GET  /api/v3/huddles/{id}/together/       the tasks and notes put on the call (ids only)
    POST /api/v3/huddles/{id}/together/       put one on; DELETE takes it off
    GET  /api/v3/huddles/{id}/ring/           whom somebody in the call can ring (MIP-3965)
    POST /api/v3/huddles/{id}/ring/           rings one member of the chat into the call
    POST /api/v3/huddles/webhook/             LiveKit tells who came, who left, and what ended

All of them answer 404 while `HUDDLES_ENABLED` is off, before anything else is looked at.

While `HUDDLES_ONLY_TEAMS` limits huddles to some teams (MIP-3703), all but the webhook also answer 404
to whoever is not a member of one of them (the web app then shows no headset), join, stay, together and ring answer
404 in a chat of another team, and live lists only the calls of those teams. The webhook is not
limited.

Everybody in the chat may join, guests and people with a View only share too: a call changes nothing in
the chat. Starting one also takes a plan that has it, Core or higher (MIP-4071). Somebody who is not in the chat gets the answer of a chat that does not
exist. The rules are in `origin/services/huddles.py`.

The demo has no huddles (`huddle_demo`): not in a demo workspace, and not for a demo visitor anywhere.
"""

from __future__ import annotations

import json
import logging
import math
import uuid

from django.conf import settings
from django.http import Http404
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from origin.models.chat.unified_models import Channel
from origin.services import (
    huddle_notices,
    huddle_quiet,
    huddle_ring,
    huddle_together,
    huddles,
    livekit,
)
from origin.services.archive import archived_chat_response
from origin.services.channel_scope import is_chat_member
from origin.services.throttles import HuddleJoinThrottle, HuddleRingThrottle, with_defaults
from origin.views.common.base_auth_api_view import AuthenticatedAPIView
from origin.views.public.anonymous_throttle import McpAnonymousThrottle

logger = logging.getLogger(__name__)

MAX_WEBHOOK_BYTES = 256 * 1024
# The largest id a row can have.
MAX_ID = 2**63 - 1


class _HuddleSwitch:
    """404 while huddles are off, whoever asks and whatever they send."""

    def initial(self, request, *args, **kwargs):
        if not huddles.enabled():
            raise Http404
        super().initial(request, *args, **kwargs)


def _device_id(request):
    """The id the caller's browser registered for notifications, if it says."""
    body = request.data
    return body.get("deviceId") if hasattr(body, "get") else None


class HuddleJoinView(_HuddleSwitch, AuthenticatedAPIView):
    throttle_classes = with_defaults(HuddleJoinThrottle)

    def post(self, request, channel_id):
        channel = Channel.objects.filter(
            id=channel_id, is_deleted=False, team__is_deleted=False
        ).first()
        if channel is None or not is_chat_member(channel.id, request.user.id):
            raise Http404("Channel not found.")
        # The boundary of the pilot: answered like huddles that are off.
        if not (huddles.team_has_huddles(channel.team_id) and huddles.has_huddles(request.user.id)):
            raise Http404
        if refused := archived_chat_response(channel):
            return refused
        if request.user.is_demo or channel.team.is_demo:
            return Response(
                {"error": "Huddles are not available in the demo.", "code": "huddle_demo"},
                status=status.HTTP_403_FORBIDDEN,
            )
        if huddles.is_self_chat(channel):
            return Response(
                {"error": "A huddle needs somebody else in the chat.", "code": "self_chat"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            joined = huddles.join(channel, request.user)
        except huddles.HuddleRefused as refusal:
            return Response(refusal.body, status=refusal.status)
        huddle_notices.acted_on(joined.huddle.pk, request.user.id, _device_id(request))
        response = Response(
            {
                "huddle": huddles.describe(joined.huddle, joined.people),
                "participantId": str(joined.participant.pk),
                "url": settings.LIVEKIT_URL,
                "token": joined.token,
                "tokenSeconds": livekit.TOKEN_SECONDS,
            }
        )
        response["Cache-Control"] = "no-store"
        return response


class LiveHuddlesView(_HuddleSwitch, AuthenticatedAPIView):
    """`huddles`: running now. `missed`: the direct-message ones of the last day that ended without
    me. `dismissed`: those of `huddles` that I declined or was already in, so they do not ring
    (MIP-3895). `quiet`: those of `huddles` that show without ringing (MIP-3953). `rings`: those of
    `huddles` that somebody is ringing me into (MIP-3965). `canStart`: whether my plan lets me start
    one (MIP-4071)."""

    def get(self, request):
        user_id = request.user.id
        if not huddles.has_huddles(user_id):
            raise Http404
        live = huddles.live_huddles(user_id)
        live_ids = [h["huddleId"] for h in live]
        rings = huddle_ring.rings_for(user_id, live_ids)
        ringing = {ring["huddleId"] for ring in rings}
        # Somebody who was in a call and left is rung like anybody else.
        dismissed = [
            *huddles.dismissed_ids(user_id, live_ids),
            *(i for i in huddles.been_in(user_id, live_ids) if i not in ringing),
        ]
        return Response(
            {
                "huddles": live,
                "missed": huddles.missed_huddles(user_id),
                "dismissed": dismissed,
                "quiet": huddle_quiet.quiet_ids(user_id, live_ids),
                "rings": rings,
                "canStart": huddles.can_start(user_id),
            }
        )


class HuddleDismissView(_HuddleSwitch, AuthenticatedAPIView):
    """204 for a member of the huddle's chat. Anyone else gets the answer of huddles that are off."""

    def post(self, request, huddle_id):
        user_id = request.user.id
        if not (
            huddles.has_huddles(user_id)
            and huddles.dismiss(huddle_id, user_id, _device_id(request))
        ):
            raise Http404
        return Response(status=status.HTTP_204_NO_CONTENT)


class HuddleStayView(_HuddleSwitch, AuthenticatedAPIView):
    """204 for somebody who is in the call. Anyone else gets the answer of huddles that are off."""

    def post(self, request, huddle_id):
        if not (huddles.has_huddles(request.user.id) and huddles.stay(huddle_id, request.user.id)):
            raise Http404
        return Response(status=status.HTTP_204_NO_CONTENT)


def _is_id(value) -> bool:
    return type(value) is int and 0 < value <= MAX_ID


def _item(body) -> dict | None:
    """The ids that name a task or a note, and nothing else of what was sent."""
    if not hasattr(body, "get") or not _is_id(body.get("id")):
        return None
    if body.get("kind") == "task" and _is_id(body.get("projectId")):
        return {"kind": "task", "id": body["id"], "projectId": body["projectId"]}
    note_type = body.get("noteType")
    if body.get("kind") == "note" and type(note_type) is int and note_type in (1, 2, 3):
        return {"kind": "note", "id": body["id"], "noteType": note_type}
    return None


class HuddleTogetherView(_HuddleSwitch, AuthenticatedAPIView):
    """The tasks and notes on a call (MIP-3966). Somebody who is not in the call gets the answer of
    huddles that are off."""

    def _answer(self, listed) -> Response:
        if listed is None:
            raise Http404
        return Response({"items": listed})

    def _change(self, request, huddle_id, change) -> Response:
        item = _item(request.data)
        if item is None:
            return Response(
                {"error": "Name a task or a note.", "code": "bad_item"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return self._answer(change(huddle_id, request.user.id, item))

    def get(self, request, huddle_id):
        return self._answer(huddle_together.items(huddle_id, request.user.id))

    def post(self, request, huddle_id):
        return self._change(request, huddle_id, huddle_together.put)

    def delete(self, request, huddle_id):
        return self._change(request, huddle_id, huddle_together.take_off)


class HuddleRingView(_HuddleSwitch, AuthenticatedAPIView):
    """For somebody who is in the call (MIP-3965). Anyone else, and a person to ring who is not a
    member of the chat who can join, get the answer of huddles that are off."""

    throttle_classes = with_defaults(HuddleRingThrottle)

    def _call(self, request, huddle_id):
        huddle = huddle_ring.in_call(huddle_id, request.user.id)
        if huddle is None:
            raise Http404
        return huddle

    def get(self, request, huddle_id):
        huddle = self._call(request, huddle_id)
        response = Response({"people": huddle_ring.ringable(huddle, request.user.id)})
        response["Cache-Control"] = "no-store"
        return response

    def post(self, request, huddle_id):
        huddle = self._call(request, huddle_id)
        try:
            target = str(uuid.UUID(str(request.data.get("userId"))))
        except ValueError:
            raise Http404 from None
        if not huddle_ring.ring(huddle, request.user.id, target):
            raise Http404
        return Response(status=status.HTTP_204_NO_CONTENT)


class HuddleWebhookThrottle(McpAnonymousThrottle):
    """Requests to the webhook that LiveKit did not sign, per address (MIP-3661). Counted where they
    are refused, as for MCP, and not in `throttle_classes`: a signed event is never counted and never
    refused, however many come at once and wherever they come from."""

    scope = "huddle_webhook"
    rate = "60/min"


class HuddleWebhookView(_HuddleSwitch, APIView):
    """Called by LiveKit. 200 for everything it need not send again, also what we ignore; 500 only
    when writing failed, and then nothing was written, so sending it again does the whole of it.
    Too many requests without a valid signature are answered 429 (`HuddleWebhookThrottle`)."""

    permission_classes = [permissions.AllowAny]
    authentication_classes: list = []

    def _refuse(self, request, detail: str, code: int) -> Response:
        throttle = HuddleWebhookThrottle()
        if not throttle.allow_request(request, self):
            wait = max(1, math.ceil(throttle.wait() or 60))
            return Response(
                {"detail": "too_many_requests"},
                status=status.HTTP_429_TOO_MANY_REQUESTS,
                headers={"Retry-After": str(wait)},
            )
        logger.warning("LiveKit webhook: %s", detail)
        return Response({"detail": detail}, status=code)

    def post(self, request):
        try:
            size = int(request.META.get("CONTENT_LENGTH") or 0)
        except ValueError:
            size = 0
        if size > MAX_WEBHOOK_BYTES or len(request.body) > MAX_WEBHOOK_BYTES:
            return self._refuse(request, "too_large", status.HTTP_413_REQUEST_ENTITY_TOO_LARGE)
        # The signature covers the raw bytes, so it is checked before anything is parsed.
        if not livekit.verify_webhook(request.body, request.META.get("HTTP_AUTHORIZATION", "")):
            return self._refuse(request, "invalid_signature", status.HTTP_401_UNAUTHORIZED)
        try:
            event = json.loads(request.body)
        except (ValueError, RecursionError):
            event = None
        if not isinstance(event, dict):
            return Response({"detail": "bad_json"}, status=status.HTTP_400_BAD_REQUEST)
        try:
            changed = huddles.apply_event(event)
        except Exception:  # noqa: BLE001 - answered 500 so LiveKit sends it again
            logger.exception("LiveKit webhook: processing failed")
            return Response({"detail": "error"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
        return Response({"detail": "ok" if changed else "ignored"})
