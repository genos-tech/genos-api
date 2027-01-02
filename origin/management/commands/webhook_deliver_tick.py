"""Drain the webhook outbox.

Makes a pass every minute. Each pass claims due deliveries atomically,
POSTs them, and either marks them sent or schedules a backed-off retry.

⚠️ **The cron does not run every minute — this command does.** Railway
will not schedule anything more often than every 5 minutes, so the service
fires `*/5` and passes `--drain-seconds`; `CronCommand.drain_passes` makes
the one-minute passes inside that single run. `* * * * *` was asked for
here too, and does not degrade to five-minutely — it does not run at all
until somebody triggers the job by hand in the Railway UI, which is how
this was found.

Modelled on `email_notify_tick`, which is the proven outbox in this
repo, with the one addition that path lacks: `next_attempt_at`. Email
retries flat every 5 minutes because its destination is one provider we
have a contract with. A customer's endpoint may be down for hours, and
retrying it every tick is both rude and useless.

⚠️ **A failing customer endpoint logs at WARNING, never ERROR.**
`CronCommand` fails the whole run on any ERROR (that is its entire
purpose), so logging a 500 from someone else's server at ERROR would
turn every flaky integration into a red cron and train everyone to
ignore it. Same precedent as `email_notify_tick`'s transient-mail
branch. ERROR is reserved for *our* failures.
"""

from __future__ import annotations

import logging

from cryptography.fernet import InvalidToken
from django.utils import timezone

from origin.management.cron_command import CronCommand
from origin.models.common.webhook_models import (
    MAX_CONSECUTIVE_FAILURES,
    WebhookDelivery,
    WebhookEndpoint,
)
from origin.services import crypto
from origin.services.webhook_delivery import backoff_for, post_delivery

log = logging.getLogger("origin.webhooks")

MAX_ATTEMPTS = 5
# A row still SENDING after this long belonged to a worker that died.
STALE_CLAIM_MINUTES = 15
DEFAULT_LIMIT = 200


class Command(CronCommand):
    help = "Deliver pending outbound webhooks."

    def add_arguments(self, parser):
        parser.add_argument(
            "--limit",
            type=int,
            default=DEFAULT_LIMIT,
            help="Max deliveries per pass. A brake, not a scheduler.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Claim nothing and send nothing; just report what is due.",
        )

    def handle(self, *args, **options):
        if options["dry_run"]:
            # Reported once, never drained: it mutates nothing worth
            # repeating and "what is due" is a question about now.
            self._one_pass(limit=options["limit"], dry_run=True)
            return

        # Every delivery is signed with a secret stored encrypted, so a
        # missing key would fail each one; say so once, up front.
        crypto.require_keyring()

        # Empty marker for a single pass, so a hand-run keeps the exact
        # output the runbook tells people to read.
        draining = (options.get("drain_seconds") or 0) > 0
        for number in self.drain_passes(**options):
            self._one_pass(
                limit=options["limit"],
                dry_run=False,
                marker=f" [pass {number}]" if draining else "",
            )

    def _one_pass(self, *, limit: int, dry_run: bool, marker: str = "") -> None:
        # Per pass, not per run — a drained run spans minutes, and rows
        # become due (and claims go stale) while it is still going.
        now = timezone.now()

        # Stale sweep first, so a row orphaned by a crashed pass rejoins
        # this one rather than waiting for a human.
        revived = WebhookDelivery.objects.filter(
            status=WebhookDelivery.STATUS_SENDING,
            claimed_at__lt=now - timezone.timedelta(minutes=STALE_CLAIM_MINUTES),
        ).update(status=WebhookDelivery.STATUS_PENDING, claimed_at=None)
        if revived:
            log.warning("webhook_deliver: revived %s stale delivery row(s)", revived)

        due = WebhookDelivery.objects.filter(
            status=WebhookDelivery.STATUS_PENDING,
            attempts__lt=MAX_ATTEMPTS,
        ).filter(next_attempt_at__isnull=True) | WebhookDelivery.objects.filter(
            status=WebhookDelivery.STATUS_PENDING,
            attempts__lt=MAX_ATTEMPTS,
            next_attempt_at__lte=now,
        )
        due_ids = list(due.values_list("id", flat=True)[:limit])

        if dry_run:
            self.stdout.write(f"{len(due_ids)} delivery(ies) due")
            return

        if not due_ids:
            return

        # The filter IS the lock: only rows still PENDING are taken, so
        # two overlapping passes cannot claim the same row.
        claimed = WebhookDelivery.objects.filter(
            id__in=due_ids, status=WebhookDelivery.STATUS_PENDING
        ).update(status=WebhookDelivery.STATUS_SENDING, claimed_at=now)
        if not claimed:
            return

        rows = WebhookDelivery.objects.filter(
            id__in=due_ids, status=WebhookDelivery.STATUS_SENDING
        ).select_related("endpoint")

        sent = failed = 0
        unreadable: set = set()
        for row in rows:
            endpoint = row.endpoint
            # Read again for each row, not from the pass's copy: a pass runs for minutes, and an
            # endpoint switched off meanwhile (by support, say) must get nothing more.
            if (
                endpoint is None
                or not WebhookEndpoint.objects.filter(pk=endpoint.pk, is_active=True).exists()
            ):
                # Disabled between enqueue and delivery — drop it rather
                # than retrying against an endpoint somebody turned off.
                row.status = WebhookDelivery.STATUS_FAILED
                row.last_error = "endpoint inactive"
                row.save(update_fields=["status", "last_error"])
                continue

            try:
                secret = endpoint.secret
            except InvalidToken:
                self._hold_unreadable(row, endpoint, unreadable)
                continue

            status_code, error = post_delivery(
                url=endpoint.url,
                secret=secret,
                event=row.event,
                delivery_id=str(row.id),
                payload=row.payload,
            )
            row.attempts += 1
            row.last_status_code = status_code
            row.last_error = error[:300]

            if not error:
                row.status = WebhookDelivery.STATUS_SENT
                row.sent_at = timezone.now()
                row.claimed_at = None
                sent += 1
                if endpoint.consecutive_failures:
                    WebhookEndpoint.objects.filter(pk=endpoint.pk).update(consecutive_failures=0)
            else:
                failed += 1
                if row.attempts >= MAX_ATTEMPTS:
                    row.status = WebhookDelivery.STATUS_FAILED
                else:
                    row.status = WebhookDelivery.STATUS_PENDING
                    row.next_attempt_at = timezone.now() + backoff_for(row.attempts)
                row.claimed_at = None
                self._record_endpoint_failure(endpoint)

            row.save(
                update_fields=[
                    "status",
                    "attempts",
                    "last_status_code",
                    "last_error",
                    "next_attempt_at",
                    "claimed_at",
                    "sent_at",
                ]
            )

        # WARNING, not ERROR — see the module docstring.
        if failed:
            log.warning("webhook_deliver: %s sent, %s failed", sent, failed)
        self.stdout.write(f"webhook_deliver: {sent} sent, {failed} failed{marker}")

    @staticmethod
    def _hold_unreadable(row: WebhookDelivery, endpoint: WebhookEndpoint, seen: set) -> None:
        """Set aside a row whose endpoint secret no key in the ring opens.

        That is our key problem, not the receiver's, so none of the usual
        failure bookkeeping applies: the attempt isn't spent (the row must
        survive until the key is fixed, not drift to FAILED), and the
        endpoint's `consecutive_failures` isn't touched (ten of these would
        disable a customer's endpoint over our mistake). The row goes back
        to PENDING, held for `STALE_CLAIM_MINUTES` so the next drained pass
        doesn't re-claim it, re-decrypt it and log it again.

        ERROR, unlike a customer failure: `CronCommand` turns that into a
        red run, which is what should tell somebody the keyring and the
        data have drifted. It's logged once per endpoint per pass, not per
        row, and never carries the ciphertext or the secret.
        """
        row.status = WebhookDelivery.STATUS_PENDING
        row.claimed_at = None
        row.next_attempt_at = timezone.now() + timezone.timedelta(minutes=STALE_CLAIM_MINUTES)
        row.save(update_fields=["status", "claimed_at", "next_attempt_at"])
        if endpoint.pk not in seen:
            seen.add(endpoint.pk)
            log.error(
                "webhook_deliver: endpoint %s has a signing secret no key in "
                "FIELD_ENCRYPTION_KEYS opens; its deliveries are on hold, not failed",
                endpoint.pk,
            )

    @staticmethod
    def _record_endpoint_failure(endpoint: WebhookEndpoint) -> None:
        count = endpoint.consecutive_failures + 1
        fields = {"consecutive_failures": count}
        if count >= MAX_CONSECUTIVE_FAILURES:
            # A URL that has failed this many times in a row is not
            # coming back on its own, and leaving it enabled means it
            # consumes cron budget forever.
            fields["is_active"] = False
            fields["disabled_at"] = timezone.now()
            log.warning(
                "webhook_deliver: disabling endpoint %s after %s consecutive failures",
                endpoint.id,
                count,
            )
        # Only one that is still on: a failed send must not overwrite when, or by what, it was
        # switched off meanwhile.
        WebhookEndpoint.objects.filter(pk=endpoint.pk, is_active=True).update(**fields)
