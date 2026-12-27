"""The last safety net for the disk that holds every upload (MIP-4075).

The limits per person (`stored_files`) do not add up to the size of the disk, so the disk is watched
as a whole too:

  * over `WARN_PERCENT` full, the operator gets an alert;
  * an upload that would leave less than `reserve_bytes` free is refused, with an alert of its own.
    The rest is kept so that nothing meets a disk that is really full: a write that fails half way
    loses a file, while a refusal says so before anything is stored.

Only backend-django has the volume, so only it can measure: `check` runs when the outside probe asks
for `AlertingHealthView` (every 10 minutes), never in a cron's own container.
"""

from __future__ import annotations

import logging
import shutil
from dataclasses import dataclass

from django.conf import settings

from origin.models.common.ops_models import OpsAlertKind
from origin.services import ops_alerts

logger = logging.getLogger(__name__)

WARN_PERCENT = 80
#: Kept free: this share of the disk, and never more than `RESERVE_MAX_BYTES`, so that a large disk
#: does not refuse uploads with many gigabytes left.
RESERVE_PERCENT = 5
RESERVE_MAX_BYTES = 1024**3

ALERT_FILLING = "media_disk:filling"
ALERT_FULL = "media_disk:full"


@dataclass(frozen=True)
class Disk:
    total: int
    free: int

    @property
    def used_percent(self) -> int:
        return round(100 * (self.total - self.free) / self.total)

    @property
    def reserve_bytes(self) -> int:
        return min(self.total * RESERVE_PERCENT // 100, RESERVE_MAX_BYTES)

    def has_room_for(self, size: int) -> bool:
        return self.free - size >= self.reserve_bytes


def measure() -> Disk | None:
    """None when it cannot be read; then nothing is refused and nothing is reported."""
    try:
        usage = shutil.disk_usage(settings.MEDIA_ROOT)
    except OSError as exc:
        # A folder that nothing was stored in yet is normal on a new machine.
        if not isinstance(exc, FileNotFoundError):
            logger.warning("media_disk: the disk could not be read (%s)", type(exc).__name__)
        return None
    return Disk(total=usage.total, free=usage.free) if usage.total else None


def _detail(disk: Disk) -> dict:
    return {
        "percent": disk.used_percent,
        "threshold": WARN_PERCENT,
        "free_mb": disk.free // 2**20,
        "total_mb": disk.total // 2**20,
    }


def _alert_full(disk: Disk) -> None:
    ops_alerts.raise_alert(
        OpsAlertKind.MEDIA_DISK,
        ALERT_FULL,
        f"The uploads disk is {disk.used_percent}% full: uploads are refused until it has room",
        _detail(disk),
    )


def refuses(size: int) -> bool:
    """Would storing `size` more bytes eat into what is kept free? The operator is told if so."""
    disk = measure()
    if disk is None or disk.has_room_for(size):
        return False
    _alert_full(disk)
    return True


def check() -> None:
    """Open, update or close the two alerts from what the disk says now."""
    disk = measure()
    if disk is None:
        return
    if disk.used_percent >= WARN_PERCENT:
        ops_alerts.raise_alert(
            OpsAlertKind.MEDIA_DISK,
            ALERT_FILLING,
            f"The uploads disk is {disk.used_percent}% full (alert at {WARN_PERCENT}%)",
            _detail(disk),
        )
    else:
        ops_alerts.resolve_alert(ALERT_FILLING)
    if not disk.has_room_for(0):
        _alert_full(disk)
    # The largest file any plan may send fits again.
    elif disk.has_room_for(_largest_upload()):
        ops_alerts.resolve_alert(ALERT_FULL)


def _largest_upload() -> int:
    from origin.views.utils.upload_limits import ABSOLUTE_MAX_UPLOAD_BYTES  # noqa: PLC0415

    return ABSOLUTE_MAX_UPLOAD_BYTES
