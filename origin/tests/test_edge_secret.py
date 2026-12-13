"""The edge-proxy header check (MIP-3088): off by default, observe, then enforce.

SimpleTestCase: the liveness view answers without a database, and the other requests are
for a path that does not exist, so nothing here needs one.
"""

from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, override_settings

from origin.middleware.edge_secret import EdgeSecretMiddleware

HEADER = "HTTP_X_GENOS_EDGE"
SECRET = "test-edge-value-0123456789"
OTHER = "test-edge-value-next-9876543210"
PRIVATE_HOST = "backend-django.railway.internal:8000"


class EdgeSecretTests(SimpleTestCase):
    def call(self, path="/api/v2/tasks/", **meta):
        seen = {}

        def view(request):
            seen["meta"] = dict(request.META)
            return HttpResponse("ok")

        request = RequestFactory().get(path, **meta)
        return EdgeSecretMiddleware(view)(request), seen

    @override_settings(GENOS_EDGE_SECRET="", GENOS_EDGE_ENFORCE=False)
    def test_off_by_default(self):
        response, seen = self.call(**{HEADER: SECRET})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("X-Genos-Edge-Check", response)
        self.assertNotIn(HEADER, seen["meta"])

    @override_settings(GENOS_EDGE_SECRET="", GENOS_EDGE_ENFORCE=True)
    def test_enforce_without_a_secret_stays_off(self):
        self.assertEqual(self.call()[0].status_code, 200)

    @override_settings(GENOS_EDGE_SECRET=SECRET, GENOS_EDGE_ENFORCE=False)
    def test_observe_refuses_nothing_and_says_what_arrived(self):
        for meta, expected in (
            ({}, "missing"),
            ({HEADER: "wrong"}, "missing"),
            ({HEADER: SECRET}, "ok"),
        ):
            response, _ = self.call(**meta)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response["X-Genos-Edge-Check"], expected)

    @override_settings(GENOS_EDGE_SECRET=SECRET, GENOS_EDGE_ENFORCE=False)
    def test_observe_logs_who_would_be_refused(self):
        with self.assertLogs("origin.edge", "WARNING") as logs:
            self.call("/api/v2/some-token-path/", **{HEADER: "wrong-value"})
        self.assertIn("edge.missing", logs.output[0])
        self.assertNotIn("wrong-value", logs.output[0])
        self.assertNotIn("some-token-path", logs.output[0])
        with self.assertNoLogs("origin.edge", "WARNING"):
            self.call(**{HEADER: SECRET})
            self.call("/api/v2/health/")
            self.call(HTTP_HOST=PRIVATE_HOST)

    @override_settings(GENOS_EDGE_SECRET=SECRET, GENOS_EDGE_ENFORCE=True)
    def test_enforce_refuses_a_missing_or_wrong_value(self):
        for meta in ({}, {HEADER: ""}, {HEADER: "wrong"}, {HEADER: SECRET + "x"}, {HEADER: "é"}):
            response, seen = self.call(**meta)
            self.assertEqual(response.status_code, 403, meta)
            self.assertEqual(seen, {}, "the view must not run")

    @override_settings(GENOS_EDGE_SECRET=SECRET, GENOS_EDGE_ENFORCE=True)
    def test_the_right_value_passes_and_is_not_passed_on(self):
        response, seen = self.call(**{HEADER: SECRET})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(HEADER, seen["meta"])
        self.assertNotIn("X-Genos-Edge-Check", response)

    @override_settings(GENOS_EDGE_SECRET=f"{SECRET}, {OTHER}", GENOS_EDGE_ENFORCE=True)
    def test_either_value_passes_while_it_is_being_changed(self):
        self.assertEqual(self.call(**{HEADER: SECRET})[0].status_code, 200)
        self.assertEqual(self.call(**{HEADER: OTHER})[0].status_code, 200)

    @override_settings(GENOS_EDGE_SECRET="abc,def,ghi", GENOS_EDGE_ENFORCE=True)
    def test_a_value_that_contains_commas_passes_whole(self):
        self.assertEqual(self.call(**{HEADER: "abc,def,ghi"})[0].status_code, 200)

    @override_settings(GENOS_EDGE_SECRET=SECRET, GENOS_EDGE_ENFORCE=True)
    def test_private_network_call_passes(self):
        self.assertEqual(self.call(HTTP_HOST=PRIVATE_HOST)[0].status_code, 200)

    @override_settings(GENOS_EDGE_SECRET=SECRET, GENOS_EDGE_ENFORCE=True)
    def test_private_network_needs_both_signs(self):
        forwarded, _ = self.call(HTTP_HOST=PRIVATE_HOST, HTTP_X_FORWARDED_FOR="203.0.113.7")
        self.assertEqual(forwarded.status_code, 403)
        public_host, _ = self.call(HTTP_HOST="api.genosai.dev")
        self.assertEqual(public_host.status_code, 403)

    @override_settings(GENOS_EDGE_SECRET=SECRET, GENOS_EDGE_ENFORCE=True)
    def test_only_the_liveness_probe_is_open(self):
        self.assertEqual(self.call("/api/v2/health/")[0].status_code, 200)
        self.assertEqual(self.call("/api/v2/health/alerting/")[0].status_code, 403)

    @override_settings(
        GENOS_EDGE_SECRET=SECRET, GENOS_EDGE_ENFORCE=True, ALLOWED_HOSTS=["testserver"]
    )
    def test_it_is_installed(self):
        refused = self.client.get("/no-such-page/")
        self.assertEqual(refused.status_code, 403)
        self.assertEqual(refused.json()["code"], "edge_required")
        self.assertEqual(self.client.get("/no-such-page/", **{HEADER: SECRET}).status_code, 404)
