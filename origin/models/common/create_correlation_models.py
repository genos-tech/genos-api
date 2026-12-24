"""Which item a create request made, by the id the client gave it (MIP-3600).

The rules are in `services/create_correlation.py`. A row is written in the same transaction as the
item and removed after 30 days by `prune_housekeeping`.
"""

from __future__ import annotations

from django.db import models

from origin.models.common.team_models import TeamMaster
from origin.models.common.user_models import CustomUser


class CreateCorrelation(models.Model):
    user = models.ForeignKey(CustomUser, on_delete=models.CASCADE, related_name="+")
    # The team of the item, so it goes when the team is deleted.
    team = models.ForeignKey(
        TeamMaster, on_delete=models.CASCADE, to_field="team_id", related_name="+", null=True
    )
    # The request's `correlation_id`.
    correlation_id = models.UUIDField()
    kind = models.CharField(max_length=16)
    # The item's id in the table `kind` names. Null only inside the transaction that creates it.
    item_id = models.BigIntegerField(null=True)
    ts_created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        db_table = "create_correlation"
        constraints = [
            models.UniqueConstraint(
                fields=["user", "correlation_id"], name="uniq_create_correlation_user_id"
            ),
        ]
