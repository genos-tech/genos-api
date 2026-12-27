"""A service notice mailed once to every account that is a real person (MIP-4062).

For a change of the terms (Article 14) and the like. It is a service notice, so the person's mail
settings are not asked and there is no unsubscribe link: the text must hold nothing that sells.
Who is left out, and why, is `_skip_reason`. Sent only by `manage.py send_service_notice`, by
hand: nothing schedules it.

Once per address: see `ServiceNoticeDelivery`. Never logs or returns an address: ids and counts.
"""

from __future__ import annotations

import logging
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field

from anymail.exceptions import (
    AnymailInvalidAddress,
    AnymailSerializationError,
    AnymailUnsupportedFeature,
)
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.core.validators import validate_email
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.template.loader import get_template
from django.utils import timezone
from urllib3.exceptions import ConnectTimeoutError, NewConnectionError

from apis.request_id import describe_exception
from origin.models.common.service_notice_models import ServiceNoticeDelivery
from origin.models.common.team_models import TeamMaster
from origin.models.common.user_models import CustomUser
from origin.services import blind_index, email_suppression
from origin.services.email import send_templated_email

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Notice:
    subject: str
    # `origin/templates/emails/<template_base>.txt` and `.html`.
    template_base: str


NOTICES = {
    # DRAFT wording: Ken approves it before the first `--apply`.
    "terms-2027-01": Notice(
        subject=(
            "利用規約とプライバシーポリシーの改定のお知らせ（2027年1月3日から） / "
            "Our terms and privacy policy change on January 3, 2027"
        ),
        template_base="notice_terms_2027_01",
    ),
}

# Why an account gets no mail. Each account is counted under the first that fits.
SKIP_CLOSED = "deleted or deactivated"
SKIP_DEMO = "demo"
SKIP_SYSTEM = "system"
SKIP_TEST = "test or internal"
SKIP_UNVERIFIED = "email never verified"
SKIP_NO_ADDRESS = "no real address"
SKIP_BOUNCED = "address bounced, complained or blocked by hand"
SKIP_SENT = "already sent"
SKIP_UNCONFIRMED = "claimed before with no answer from the provider (not sent again)"

# Domains that can never receive mail: the placeholders of a sign-in without an address and of a
# deleted account (RFC 2606 / 6761 names).
_DEAD_SUFFIXES = (".invalid", ".local", ".localhost", ".test", ".example")
_DEAD_DOMAINS = {"example.com", "example.net", "example.org"}

# Waits before trying one mail again when the provider says "too many requests".
_RATE_LIMIT_WAITS = (2.0, 5.0)

# This many failures in a row that are not about one address (no answer, no connection, a bad key,
# a used-up quota) is an outage: stop, so the rest stay unclaimed for a later run. A refusal of one
# address (400, 422) does not count: a few bad ones must not keep everyone after them waiting.
_MAX_OUTAGE_IN_A_ROW = 5
_OUTAGE_STATUSES = {401, 403, 429}

# Raised while the message is still being built: nothing was posted.
_NOT_POSTED = (
    AnymailInvalidAddress,
    AnymailSerializationError,
    AnymailUnsupportedFeature,
    ImproperlyConfigured,
)


@dataclass
class Result:
    recipients: int = 0  # who would get it (dry run)
    sent: int = 0
    failed: int = 0  # certainly not sent: a later run tries again
    unknown: int = 0  # no answer: never tried again
    skipped: Counter = field(default_factory=Counter)
    stopped: bool = False  # gave up after `_MAX_OUTAGE_IN_A_ROW`; some accounts were not looked at
    failed_ids: list[str] = field(default_factory=list)
    unknown_ids: list[str] = field(default_factory=list)


def _reviewer_ids() -> set:
    """App-store and directory reviewer accounts: ordinary users who own a demo team."""
    return set(
        TeamMaster.objects.filter(is_demo=True, owner__is_demo=False).values_list(
            "owner_id", flat=True
        )
    )


def _is_real_address(address: str) -> bool:
    try:
        validate_email(address)
    except ValidationError:
        return False
    domain = address.rsplit("@", 1)[1].lower()
    return domain not in _DEAD_DOMAINS and not domain.endswith(_DEAD_SUFFIXES)


def _skip_reason(user: CustomUser, key: str, reviewers: set) -> str | None:
    if user.is_deleted or not user.is_active:
        return SKIP_CLOSED
    if user.is_demo:
        return SKIP_DEMO
    if user.is_system_user:
        return SKIP_SYSTEM
    if user.is_internal or user.pk in reviewers:
        return SKIP_TEST
    # An email sign-up that never clicked the link: the address may be somebody else's.
    if user.primary_auth_provider == "email" and not user.is_email_verified:
        return SKIP_UNVERIFIED
    address = (user.email or "").strip()
    if not _is_real_address(address):
        return SKIP_NO_ADDRESS
    earlier = (
        ServiceNoticeDelivery.objects.filter(notice_key=key)
        .filter(Q(user_id=user.pk) | Q(address_hash__in=blind_index.USER_EMAIL.candidates(address)))
        .values_list("ts_sent", flat=True)
    )
    if earlier:
        return SKIP_SENT if any(earlier) else SKIP_UNCONFIRMED
    if email_suppression.is_suppressed(address):
        return SKIP_BOUNCED
    return None


def _claim(user: CustomUser, key: str) -> ServiceNoticeDelivery | None:
    """Write the record before the send. None when another run wrote it first."""
    try:
        with transaction.atomic():
            return ServiceNoticeDelivery.objects.create(
                notice_key=key,
                user_id=user.pk,
                address_hash=blind_index.USER_EMAIL.compute(user.email.strip()),
            )
    except IntegrityError:
        return None


def _refused(exc: Exception) -> int | None:
    """The provider's 4xx status when it certainly did not take the mail, else None."""
    status = getattr(exc, "status_code", None)
    return status if isinstance(status, int) and 400 <= status < 500 else None


def _never_left(exc: BaseException) -> bool:
    """True when the request certainly never reached the provider: it was not built, or no
    connection was opened (a name that does not resolve, a refusal, a connect timeout). A read
    timeout or a dropped connection is not this: the mail may have been taken."""
    if isinstance(exc, _NOT_POSTED):
        return True
    seen: set[int] = set()
    stack: list = [exc]
    while stack:
        item = stack.pop()
        if not isinstance(item, BaseException) or id(item) in seen:
            continue
        seen.add(id(item))
        if isinstance(item, (NewConnectionError, ConnectTimeoutError)):
            return True
        # requests wraps urllib3's MaxRetryError in `args`, and its cause in `reason`.
        stack.extend([item.__cause__, item.__context__, getattr(item, "reason", None), *item.args])
    return False


def _send_one(user: CustomUser, notice: Notice, sleep: Callable[[float], None]) -> None:
    waits = iter(_RATE_LIMIT_WAITS)
    while True:
        try:
            send_templated_email(
                to=user.email.strip(),
                subject=notice.subject,
                template_base=notice.template_base,
                context={},
            )
            return
        except Exception as exc:
            wait = next(waits, None) if _refused(exc) == 429 else None
            if wait is None:
                raise
            sleep(wait)


def run(
    key: str,
    *,
    apply: bool = False,
    per_second: float = 2.0,
    sleep: Callable[[float], None] = time.sleep,
) -> Result:
    """Count who would get notice `key`; with `apply`, mail them, one mail each."""
    notice = NOTICES[key]
    # A template that is missing or broken must fail here, before anyone is claimed.
    for ext in ("txt", "html"):
        get_template(f"emails/{notice.template_base}.{ext}")
    out = Result()
    outage_in_a_row = 0
    reviewers = _reviewer_ids()
    attempted = False
    for user_id in list(CustomUser.objects.order_by("pk").values_list("pk", flat=True)):
        try:
            # Read now, not with the list: a long run must see an account deleted meanwhile.
            user = CustomUser.objects.filter(pk=user_id).first()
            if user is None:
                continue
            reason = _skip_reason(user, key, reviewers)
            if reason is None and apply:
                row = _claim(user, key)
                if row is None:
                    reason = SKIP_UNCONFIRMED
        except Exception as exc:  # one account must not stop the rest
            out.failed += 1
            out.failed_ids.append(str(user_id))
            logger.error("[notice] user %s: not checked: %s", user_id, describe_exception(exc))
            continue
        if reason is not None:
            out.skipped[reason] += 1
            continue
        out.recipients += 1
        if not apply:
            continue
        if attempted:
            sleep(1 / per_second)
        attempted = True
        try:
            _send_one(user, notice, sleep)
        except Exception as exc:  # one failure must not stop the rest
            status = _refused(exc)
            if status is None and not _never_left(exc):
                # It may have gone out: keep the record, so it is never sent twice.
                out.unknown += 1
                out.unknown_ids.append(str(user_id))
            else:
                out.failed += 1
                out.failed_ids.append(str(user_id))
                row.delete()
            # The exception's text can quote the address: its class and the status only.
            logger.error(
                "[notice] user %s: send failed (%s, status %s)",
                user_id,
                type(exc).__name__,
                status,
            )
            outage = status is None or status in _OUTAGE_STATUSES
            outage_in_a_row = outage_in_a_row + 1 if outage else 0
            if outage_in_a_row >= _MAX_OUTAGE_IN_A_ROW:
                out.stopped = True
                break
            continue
        outage_in_a_row = 0
        ServiceNoticeDelivery.objects.filter(pk=row.pk).update(ts_sent=timezone.now())
        out.sent += 1
    return out
