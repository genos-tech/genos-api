"""`POST /api/v2/internal/file-purge/`: the `file-purge` cron asks for a run (MIP-2281).

Not for members: the caller sends `FILE_PURGE_TRIGGER_TOKEN` (`file_purge.token_is_valid`), else 404
as if the route did not exist, also while the token is unset. The request carries no choices; `FILE_PURGE_MODE` on this service decides.
The purge itself never runs here: this starts a child process and answers.
"""

import logging

from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle
from rest_framework.views import APIView

from apis.request_id import describe_exception
from origin.services import file_purge, ops_alerts
from origin.services.throttles import RecordedThrottleMixin

logger = logging.getLogger(__name__)


class FilePurgeThrottle(RecordedThrottleMixin, AnonRateThrottle):
    """Per address, on an unauthenticated route. With the cache down it allows: the token is
    the control."""

    scope = "file_purge"


class FilePurgeTriggerView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [FilePurgeThrottle]

    def post(self, request):
        header = request.META.get("HTTP_AUTHORIZATION", "")
        token = header[len("Bearer ") :] if header.startswith("Bearer ") else ""
        if not file_purge.token_is_valid(token):
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)

        mode = file_purge.mode()
        if mode == file_purge.MODE_OFF:
            # The cron did its job: nothing was asked of this service. A run records its own.
            ops_alerts.cron_started(file_purge.CRON_NAME)
            ops_alerts.cron_succeeded(file_purge.CRON_NAME)
            return Response({"status": "off", "mode": mode})
        try:
            file_purge.start_run()
        except Exception as exc:  # noqa: BLE001 - the heartbeat and the caller both hear of it
            logger.warning("file purge could not start: %s", describe_exception(exc))
            ops_alerts.cron_failed(file_purge.CRON_NAME, describe_exception(exc))
            return Response(
                {"status": "failed", "mode": mode},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        body = {"status": "started", "mode": mode}
        # The previous run's totals, so the cron's log line shows them (counts only).
        last = file_purge.last_run_counts()
        if last:
            body["last_run"] = last
        return Response(body, status=status.HTTP_202_ACCEPTED)
