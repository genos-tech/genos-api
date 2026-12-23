"""Huddles: the calls people have in a chat (MIP-3530).

One `Huddle` is one call in one chat; one `HuddleParticipant` is one person in it. Neither row holds
a name, a title or anything that was said. What LiveKit (the media server) knows is only a room name
made of the huddle's id and a participant's own id, which nobody outside this table can map back.
"""

import uuid

from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils import timezone

from origin.models.chat.unified_models import Channel
from origin.models.common.team_models import TeamMaster

ROOM_PREFIX = "huddle-"


class Huddle(models.Model):
    """One call. Made when the first person asks to join, started when they are really in, ended when
    LiveKit closes the room. A chat has at most one that has not ended."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    channel = models.ForeignKey(Channel, on_delete=models.CASCADE, related_name="huddles")
    # The chat's own team, whose monthly minutes the call uses, whoever is in it.
    team = models.ForeignKey(
        TeamMaster, on_delete=models.CASCADE, related_name="huddles", to_field="team_id"
    )
    # LiveKit's id of the room that is open now. The room name can be used again after a room closed;
    # this cannot, so the news of an earlier room's end is told apart. Empty until the room exists.
    room_sid = models.CharField(max_length=64, blank=True, default="")
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    started_at = models.DateTimeField(null=True, blank=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    # Since when one person has been the only one in, for ending a call somebody forgot (MIP-3531).
    alone_since = models.DateTimeField(null=True, blank=True)
    # The finished time of everybody added up (two people for a minute = 120), for the monthly limit.
    # Kept here, not summed from the people, so it holds nothing about a person and survives them.
    participant_seconds = models.PositiveBigIntegerField(default=0)

    class Meta:
        db_table = "huddle"
        constraints = [
            models.UniqueConstraint(
                fields=["channel"], condition=Q(ended_at__isnull=True), name="uniq_open_huddle"
            ),
        ]
        indexes = [
            models.Index(fields=["team", "created_at"], name="huddle_team_created_idx"),
            models.Index(fields=["ended_at"], name="huddle_ended_idx"),
        ]

    @property
    def room_name(self) -> str:
        return f"{ROOM_PREFIX}{self.pk}"

    def __str__(self) -> str:
        return self.room_name


class HuddleParticipant(models.Model):
    """One person in one huddle. `id` is their identity in LiveKit: random, the same for each of their
    tabs and devices in this huddle (a second one takes the call over), another in the next huddle.
    Being put out of the call changes it (`huddles._put_out`), so nothing may point at it."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    huddle = models.ForeignKey(Huddle, on_delete=models.CASCADE, related_name="participants")
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="huddle_participations"
    )
    # In the call now, as LiveKit last told us.
    present = models.BooleanField(default=False)
    # First time in, and last time out (empty while in). Both empty: got a token, never came.
    joined_at = models.DateTimeField(null=True, blank=True)
    left_at = models.DateTimeField(null=True, blank=True)
    # The newest connection we heard of (LiveKit's id and start): what makes an event that is
    # repeated, or late, about an older connection change nothing.
    connection_sid = models.CharField(max_length=64, blank=True, default="")
    connected_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "huddle_participant"
        constraints = [
            models.UniqueConstraint(fields=["huddle", "user"], name="uniq_huddle_user"),
        ]

    def __str__(self) -> str:
        return str(self.pk)
