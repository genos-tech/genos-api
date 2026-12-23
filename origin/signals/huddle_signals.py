"""A huddle whose row is deleted leaves no room behind in LiveKit (MIP-3531).

A receiver, not a call per path: chats are deleted for good in many places (a group chat, a team
purge, the demo teardown), the huddles go with them by cascade, and afterwards nothing names the
room any more.
"""

from django.db.models.signals import post_delete
from django.dispatch import receiver

from origin.models.chat.huddle_models import Huddle
from origin.services import huddles


@receiver(post_delete, sender=Huddle, dispatch_uid="huddle_row_deleted")
def close_the_room(sender, instance, **kwargs):
    huddles.huddle_row_deleted(instance)
