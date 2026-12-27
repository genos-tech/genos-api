from django.db import models


class ServiceNoticeDelivery(models.Model):
    """One service notice mailed, or being mailed, to one person (MIP-4062).

    It is what keeps a second run from mailing anyone twice: the row is written BEFORE the send
    (both unique constraints are the claim, so two runs at once cannot both take a person) and
    stamped `ts_sent` after it. The address is not stored, only its keyed hash, the same HMAC as
    `CustomUser.email_hash`, so an account deleted and made again with the same address is not
    mailed twice either (as long as the key that made it is still in `BLIND_INDEX_KEYS`: there is
    no address here to hash again). A plain UUID rather than a foreign key: the record outlives
    the account.

    `ts_sent` NULL means nobody knows whether the provider took the mail (a run that was killed,
    or an error with no answer). Such a row is never sent again.
    """

    notice_key = models.CharField(max_length=64)
    user_id = models.UUIDField()
    address_hash = models.CharField(max_length=64)
    ts_claimed = models.DateTimeField(auto_now_add=True)
    ts_sent = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["notice_key", "user_id"], name="servicenotice_one_user"
            ),
            models.UniqueConstraint(
                fields=["notice_key", "address_hash"], name="servicenotice_one_address"
            ),
        ]
