from rest_framework import status
from rest_framework.response import Response

from origin.models.common.notification_models import (
    NotificationPreference,
    PushSubscription,
)
from origin.serializers.common.notification_serializers import (
    NotificationPreferenceSerializer,
    PushSubscriptionSerializer,
)
from origin.services import linked_app, presence
from origin.services.external_grants import presence_receivers, presence_team_ids_for_user
from origin.services.session_tokens import family_of
from origin.views.common.base_auth_api_view import AuthenticatedAPIView
from origin.views.utils.request_validators import as_uuid
from origin.views.utils.roster_fields import shown_location


class NotificationPreferenceView(AuthenticatedAPIView):
    """GET / PUT the current user's web-notification preferences.

    The row is created lazily on first GET so callers always see a
    populated default response. Mutations always operate on
    `request.user`'s row, so no client-supplied user_id is required or
    accepted.
    """

    def get(self, request):
        prefs, _ = NotificationPreference.objects.get_or_create(user=request.user)
        serializer = NotificationPreferenceSerializer(prefs)
        return Response(serializer.data, status=status.HTTP_200_OK)

    def put(self, request):
        prefs, _ = NotificationPreference.objects.get_or_create(user=request.user)
        serializer = NotificationPreferenceSerializer(prefs, data=request.data, partial=True)
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data, status=status.HTTP_200_OK)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class PushSubscriptionView(AuthenticatedAPIView):
    """Register / remove the caller's Web Push subscriptions.

    POST upserts by `endpoint` (a browser re-subscribing replaces its keys
    and re-activates the row). DELETE removes one subscription by
    `endpoint` (sent on logout / permission revoke). `user` is always
    `request.user`; the endpoint is globally unique, but we still scope
    DELETE to the caller's rows so one user can't drop another's.
    """

    def post(self, request):
        serializer = PushSubscriptionSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        data = serializer.validated_data
        from origin.views.common.auth_views import _family_revoked  # noqa: PLC0415 - a heavy module

        family = family_of(request)
        # Signed out, with an access token that still has some minutes: the pushes of this sign-in
        # were ended by the sign-out, and nothing would end one that is made now.
        if _family_revoked(family):
            return Response({"error": "This session has ended."}, status=status.HTTP_403_FORBIDDEN)
        PushSubscription.objects.update_or_create(
            endpoint=data["endpoint"],
            defaults={
                "user": request.user,
                "p256dh": data["p256dh"],
                "auth": data["auth"],
                "user_agent": data.get("user_agent", ""),
                # Ties this subscription to the device whose heartbeat
                # decides whether to suppress its pushes.
                "device_id": data.get("device_id", ""),
                "session_family": family,
                "is_active": True,
            },
        )
        return Response(status=status.HTTP_204_NO_CONTENT)

    def delete(self, request):
        endpoint = request.data.get("endpoint")
        if not endpoint:
            return Response(
                {"endpoint": "This field is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        PushSubscription.objects.filter(user=request.user, endpoint=endpoint).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class PresenceHeartbeatView(AuthenticatedAPIView):
    """Mark the caller as having a visible tab (push-suppression presence).

    The frontend POSTs here on a short interval ONLY while the tab is
    visible, sending the same `device_id` it registered its push
    subscription with. The dispatcher then suppresses push for THAT
    device only — the open, focused tab gets the in-app toast, while the
    user's other devices still receive the push.

    The optional `surface` says WHICH conversation is on screen (see
    `services/presence.mark_viewing`), which lets the activity producers
    skip a sidebar row for someone already reading it. Sent on the same
    beat, plus an extra beat whenever the surface changes, so navigating
    between chats retracts the old claim promptly.

    A beat from a computer also keeps the person's iPhone quiet (MIP-4121).
    Its name (User-Agent) tells, or a link to the Mac app, or the page itself with
    `computer: true` (MIP-4122): Safari on a Mac and on an iPad have the same name.
    `team_id` is the team the page has open. A page that sends it also shows the
    Inbox items of the person's other teams, and with `all_teams: true` their
    mentions, comments and reactions too (MIP-4154). All three are only about the
    caller's own phone, and a page from before them sends none.
    """

    def post(self, request):
        device_id = str(request.data.get("device_id") or "")[:64]
        computer = (
            presence.is_computer(request.META.get("HTTP_USER_AGENT"))
            or request.data.get("computer") is True
            or device_id in linked_app.links_of(request.user)
        )
        presence.mark_beat(
            request.user.id,
            request.data.get("surface") or "",
            device_id,
            computer=computer,
            team_id=as_uuid(request.data.get("team_id")),
            all_teams=request.data.get("all_teams") is True,
        )
        return Response(status=status.HTTP_204_NO_CONTENT)

    def delete(self, request):
        """The tab went hidden — stop suppressing push for this device.

        Sent on `visibilitychange`, so push resumes the moment the user
        looks away instead of waiting out the TTL. On iOS that gap was a
        real dead zone: the page's JS is suspended long before the key
        expires, so nothing notified at all in between.
        """
        device_id = str(request.data.get("device_id") or "")[:64]
        presence.clear_visible(request.user.id, device_id)
        presence.clear_viewing(request.user.id, device_id)
        return Response(status=status.HTTP_204_NO_CONTENT)


class PresenceAppView(AuthenticatedAPIView):
    """The Mac app says that it runs and can show cards, for the browser linked to it (MIP-3655).

    POST on a short interval, DELETE when it stops. GET is asked by either of the two before a page
    raises a card: does the other one take care of it? Only ever about the caller's own devices.
    """

    def get(self, request):
        device_id = linked_app.device_id_of(request.GET.get("device_id"))
        tag = str(request.GET.get("tag") or "")[:200]
        just_left = request.GET.get("just_left") == "1"
        quiet = bool(device_id) and linked_app.shown_elsewhere(
            request.user, device_id, tag, just_left=just_left
        )
        return Response({"quiet": quiet}, status=status.HTTP_200_OK)

    def post(self, request):
        device_id = linked_app.device_id_of(request.data.get("device_id"))
        if not device_id:
            return Response({"error": "device_id is required."}, status=status.HTTP_400_BAD_REQUEST)
        # `card`: one that the server handed to it has arrived.
        if card_id := linked_app.device_id_of(request.data.get("card")):
            linked_app.app_has_card(request.user, device_id, card_id)
        linked = linked_app.app_runs(request.user, device_id)
        return Response({"linked": linked}, status=status.HTTP_200_OK)

    def delete(self, request):
        linked_app.app_stopped(request.user, linked_app.device_id_of(request.data.get("device_id")))
        return Response(status=status.HTTP_204_NO_CONTENT)


class AppLinkView(AuthenticatedAPIView):
    """The link between a browser and the Mac app on the same computer (MIP-3655).

    The browser POSTs `{device_id, side: "browser"}`, gets a `code` and opens the app with it; the
    app POSTs `{device_id, side: "app", code}`, which makes the link. Both must be signed in as the
    same person: the request is kept under the caller's own id. DELETE undoes it from either side.
    """

    def get(self, request):
        device_id = linked_app.device_id_of(request.GET.get("device_id"))
        links = linked_app.links_of(request.user)
        return Response(
            {
                "linked": bool(device_id) and (device_id in links or device_id in links.values()),
                "running": linked_app.is_app_running(request.user, device_id),
                "appSeen": linked_app.app_seen(request.user),
            },
            status=status.HTTP_200_OK,
        )

    def post(self, request):
        device_id = linked_app.device_id_of(request.data.get("device_id"))
        side = request.data.get("side")
        if not device_id or side not in ("browser", "app"):
            return Response(
                {"error": "device_id and side are required."}, status=status.HTTP_400_BAD_REQUEST
            )
        if side == "browser":
            code = linked_app.want_link(request.user, device_id)
            return Response({"linked": False, "code": code}, status=status.HTTP_202_ACCEPTED)
        code = linked_app.device_id_of(request.data.get("code"))
        linked = linked_app.accept_link(request.user, device_id, code)
        return Response({"linked": linked}, status=status.HTTP_200_OK)

    def delete(self, request):
        device_id = linked_app.device_id_of(request.data.get("device_id"))
        if device_id:
            linked_app.unlink(request.user, device_id)
        return Response(status=status.HTTP_204_NO_CONTENT)


class PresenceAudienceView(AuthenticatedAPIView):
    """Which team rooms the socket layer should publish my heartbeat to, and who in each of
    them may be sent it (`receivers`, see `presence_receivers`).

    Asked by `genos-sockets` once per heartbeat (cached there), because
    that service broadcasts online/offline into a room per team and only
    knew about the teams a person can switch into. Anyone reached through
    a cross-team share is in neither side's room, so they rendered
    permanently offline to the people they are actually working with.

    Only ever the caller's own audience. `user_id` is accepted because the
    socket layer's HTTP cache keys on the query string and would otherwise
    serve one person's audience to the next caller — it is checked against
    the token and refused if it names anyone else, which is also what
    stops that cache being poisoned with a chosen key.
    """

    def get(self, request):
        claimed = request.GET.get("user_id")
        if claimed and str(claimed) != str(request.user.id):
            return Response(
                {"error": "Only the data owner can request."},
                status=status.HTTP_403_FORBIDDEN,
            )
        team_ids = sorted(presence_team_ids_for_user(request.user.id))
        return Response(
            {
                "teamIds": team_ids,
                "receivers": presence_receivers(request.user.id, team_ids),
                "profile": presence_profile(request.user),
            },
            status=status.HTTP_200_OK,
        )


def presence_profile(user) -> dict:
    """Who a heartbeat says it is, as the server knows them.

    The socket layer used to rebroadcast whatever `user` object the client
    put on its beat, into every room above. Two things were wrong with that.
    The beat named its own `userId`, `userName` and avatar, so a member could
    overwrite a colleague's row in everyone's roster, or relabel themselves
    as that colleague. And it carried the client's whole `myself`, phone
    number and email included, plus a location the user had opted out of
    sharing, into rooms on the far side of a cross-team share. The socket
    layer now sends this instead, and takes only presence state from the
    beat (see genos-sockets `heartbeat_handlers.py`).

    Who receives it: in each room of `teamIds`, the people `receivers` names
    for that room (`presence_receivers`): the team's own people when the
    sender is one of them, whoever is on a shared thing with the sender, and
    the sender. That is colleagues and outsiders alike, so the card stays
    narrow: no email. It does not belong on a presence ping, and it reaches
    every reader through the roster.

    Location follows `location_shared` exactly as a roster row read by
    somebody else does. `timezone` is left out: the client pins it from the
    roster row, because a beat never carried it.
    """
    return {
        "userId": str(user.id),
        "userName": user.username,
        "avatarImgPath": user.profile_image_file_name or "",
        "role": user.role or "",
        "currentLocation": shown_location(
            user.current_location, user.location_shared, is_self=False
        ),
        "aboutMe": user.about_me or "",
        "tsJoined": user.ts_created_at,
    }
