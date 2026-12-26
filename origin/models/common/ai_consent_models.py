"""What a person answered when the phone app asked whether AI may be used (MIP-3489,
`services/ai_consent.py`)."""

from django.db import models

from origin.models.common.user_models import CustomUser


class AiConsent(models.Model):
    user = models.OneToOneField(
        CustomUser, on_delete=models.CASCADE, primary_key=True, related_name="+"
    )
    agreed = models.BooleanField()
    # Which wording the answer was given to (`ai_consent.VERSION`).
    version = models.CharField(max_length=32)
    ts_decided = models.DateTimeField()

    class Meta:
        db_table = "ai_consent"
