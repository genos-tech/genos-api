"""`GET /api/v2/health/` — the Railway deploy-readiness probe.

Two properties are load-bearing and worth pinning:

  * 200 WITHOUT any credentials — the prober has no JWT, so any
    accidental auth requirement (e.g. someone switching the view to the
    AuthenticatedAPIView base) would make every future deploy hang at
    "healthcheck failing" and never go live.

  * 503 when the database is unreachable — the check must mean "ready
    to serve", not "gunicorn is up", so a container with a broken
    DATABASE_URL never steals traffic from a working deployment.
"""

from unittest.mock import patch

from django.db.utils import OperationalError
from django.test import TestCase, override_settings
from django.utils import timezone
from redis.exceptions import ConnectionError as RedisConnectionError
from rest_framework.test import APIClient

from origin.models.common.ops_models import CronHeartbeat
from origin.services import ops_alerts, throttles


class HealthEndpointTests(TestCase):
    def setUp(self):
        self.client = APIClient()

    def test_ok_without_authentication(self):
        res = self.client.get("/api/v2/health/")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data, {"status": "ok"})

    def test_ignores_a_garbage_authorization_header(self):
        # Empty authentication_classes: a stray/expired token must not
        # be parsed at all, let alone 401 the probe.
        self.client.credentials(HTTP_AUTHORIZATION="Bearer not-a-jwt")
        res = self.client.get("/api/v2/health/")
        self.assertEqual(res.status_code, 200)

    def test_503_when_database_is_unreachable(self):
        with patch(
            "origin.views.common.health_views.connections"
        ) as mock_connections:
            mock_connections.__getitem__.return_value.ensure_connection.side_effect = (
                OperationalError("db down")
            )
            res = self.client.get("/api/v2/health/")
        self.assertEqual(res.status_code, 503)
        self.assertEqual(res.data["status"], "unhealthy")

class _DeadCache:
    def get(self, *args, **kwargs):
        raise RedisConnectionError("down")


@override_settings(OPS_HEALTH_TOKEN="t0ken")
class AlertingRedisTests(TestCase):
    URL = "/api/v2/health/alerting/"

    def setUp(self):
        self.client = APIClient()
        CronHeartbeat.objects.create(name=ops_alerts.TICK_NAME, last_succeeded_at=timezone.now())

    def _get(self):
        return self.client.get(self.URL, HTTP_AUTHORIZATION="Bearer t0ken")

    def test_reports_redis_reachable(self):
        res = self._get()
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data["redis"], "ok")

    def test_503_while_redis_is_unreachable_and_the_deploy_check_still_passes(self):
        with patch.object(throttles, "throttle_cache", return_value=_DeadCache()):
            res = self._get()
            deploy = self.client.get("/api/v2/health/")
        self.assertEqual(res.status_code, 503)
        self.assertEqual(res.data["redis"], "unreachable")
        self.assertEqual(deploy.status_code, 200)
