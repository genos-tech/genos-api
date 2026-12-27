"""The spec cannot fall behind the code.

`origin/views/public/openapi.py` is hand-authored. The one real thing a
generator would have given us — "the document always matches the
routes" — is bought here instead, by walking the public URLconf and
failing when a path or method is undocumented.

This is the test that makes hand-authoring safe. Delete it and the spec
becomes a stale README with a `.json` extension.
"""

import json
import re
from unittest import mock

from django.test import override_settings
from django.urls import get_resolver

from origin.models.common.api_key_models import SCOPE_WRITE, ApiKey, generate_key, hash_key
from origin.models.project.prj_models import ProjectMaster
from origin.tests.test_base import BaseAPITestCase
from origin.views.public.openapi import OPENAPI

SPEC_URL = "/api/public/v1/openapi.json"

# Django `<int:task_id>` → OpenAPI `{task_id}`.
_PARAM = re.compile(r"<[^:>]+:([^>]+)>")


def _django_to_openapi(pattern: str) -> str:
    return "/" + _PARAM.sub(r"{\1}", pattern)


def _public_routes():
    """`{path: {methods}}` for everything under `/api/public/`."""
    routes = {}
    for entry in get_resolver().url_patterns:
        for sub in getattr(entry, "url_patterns", [entry]):
            pattern = str(getattr(sub, "pattern", ""))
            if not pattern.startswith("api/public/"):
                continue
            view = getattr(sub.callback, "cls", None)
            if view is None:
                continue
            methods = {
                m
                for m in ("get", "post", "patch", "put", "delete")
                if hasattr(view, m) and m in getattr(view, "http_method_names", [])
            }
            routes[_django_to_openapi(pattern)] = methods
    return routes


class PublicOpenApiTests(BaseAPITestCase):
    def _create_with_a_key(self):
        project = ProjectMaster.objects.create(
            team=self.team, project_name="Spec", code="SPE", owner=self.user
        )
        key = generate_key()
        ApiKey.objects.create(
            user=self.user,
            team=self.team,
            name="k",
            key_hash=hash_key(key),
            prefix=key[:11],
            scope=SCOPE_WRITE,
        )
        self.client.credentials(HTTP_AUTHORIZATION=f"ApiKey {key}")
        return self.client.post(
            "/api/public/v1/tasks/",
            {"title": "New", "project_id": project.project_id},
            format="json",
        )

    def test_every_public_route_is_documented(self):
        documented = set(OPENAPI["paths"])
        for path in _public_routes():
            if path.endswith(("openapi.json", "secret-scanning/")):
                continue  # the spec does not describe itself; GitHub-only callback, not a customer API
            self.assertIn(
                path,
                documented,
                f"{path} is routed but missing from the OpenAPI document. "
                "Add it to origin/views/public/openapi.py.",
            )

    def test_every_method_on_every_route_is_documented(self):
        for path, methods in _public_routes().items():
            if path.endswith(("openapi.json", "secret-scanning/")):
                continue
            spec = OPENAPI["paths"].get(path, {})
            for method in methods:
                self.assertIn(
                    method,
                    spec,
                    f"{method.upper()} {path} is routed but undocumented.",
                )

    def test_the_document_describes_no_route_that_does_not_exist(self):
        """The other direction — a documented endpoint that 404s is worse
        than an undocumented one, because someone will build on it."""
        routed = set(_public_routes())
        for path in OPENAPI["paths"]:
            self.assertIn(
                path,
                routed,
                f"{path} is documented but not routed.",
            )

    def test_the_spec_is_served_without_credentials(self):
        """You need this document in order to work out how to
        authenticate against the rest of the API."""
        self.client.credentials()
        res = self.client.get(SPEC_URL)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data["openapi"], "3.0.3")

    def test_the_upload_route_is_listed_only_while_its_switch_is_on(self):
        self.client.credentials()
        for on in (False, True, False):
            with self.subTest(on=on), override_settings(HTML_NOTE_UPLOAD=on):
                paths = self.client.get(SPEC_URL).data["paths"]
                self.assertEqual("/api/public/v1/mcp/html-upload" in paths, on)
                self.assertIn("/api/public/v1/mcp", paths)

    def test_the_spec_is_valid_json_and_self_consistent(self):
        """Every `$ref` resolves. A dangling ref renders as a blank box in
        every viewer and is invisible in review."""
        raw = json.dumps(OPENAPI)
        for ref in set(re.findall(r'"\$ref": "#/components/schemas/([A-Za-z]+)"', raw)):
            self.assertIn(
                ref,
                OPENAPI["components"]["schemas"],
                f"$ref to an undefined schema: {ref}",
            )

    def test_the_auth_scheme_is_apikey_not_bearer(self):
        """`ApiKey` is deliberate — a key must never be mistaken for a
        session token by anything that only looks for `Bearer`. Documenting
        it wrong would send every integrator down the wrong path."""
        scheme = OPENAPI["components"]["securitySchemes"]["ApiKey"]
        self.assertEqual(scheme["in"], "header")
        self.assertEqual(scheme["name"], "Authorization")
        self.assertIn("ApiKey", scheme["description"])

    def test_write_endpoints_document_the_read_key_403(self):
        """A read-only key gets 403, not a silent no-op. That is the
        single most surprising response in the API and has to be in the
        document."""
        for path, method in (
            ("/api/public/v1/tasks/", "post"),
            ("/api/public/v1/tasks/{task_id}/", "patch"),
        ):
            self.assertIn("403", OPENAPI["paths"][path][method]["responses"], f"{method} {path}")

    def test_the_create_documents_the_monthly_limit(self):
        """The one 429 a client must not simply send again (MIP-4115)."""
        create = OPENAPI["paths"]["/api/public/v1/tasks/"]["post"]
        self.assertIn("limit_reached", create["responses"]["429"]["description"])
        with mock.patch("origin.search_engine.quota.get_quota", return_value=0):
            res = self._create_with_a_key()
        self.assertEqual(res.status_code, 429)
        schema = OPENAPI["components"]["schemas"]["MonthlyLimit"]
        self.assertEqual(set(res.data), set(schema["required"]))
        self.assertEqual(set(res.data), set(schema["properties"]))
