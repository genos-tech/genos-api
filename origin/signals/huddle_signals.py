"""What stays when the rows of huddles are deleted: no room in LiveKit (MIP-3531), and the team's
minutes of this month in the total (MIP-3553).

Receivers, not a call per path: chats are deleted for good in many places (a group chat, a team
purge, the demo teardown), the huddles go with them by cascade, and afterwards nothing names the
room any more.
"""

from django.db.models.signals import post_delete
from django.dispatch import receiver

from origin.models.chat.huddle_models import Huddle, HuddleUsage
from origin.services import huddles


@receiver(post_delete, sender=Huddle, dispatch_uid="huddle_row_deleted")
def close_the_room(sender, instance, **kwargs):
    huddles.huddle_row_deleted(instance)


@receiver(post_delete, sender=HuddleUsage, dispatch_uid="huddle_usage_row_deleted")
def keep_its_minutes_in_the_total(sender, instance, **kwargs):
    huddles.usage_row_deleted(instance)
