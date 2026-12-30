from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from cjob.api.app import create_app
from cjob.api.auth import extract_bearer


@pytest.fixture
def app(settings):
    with patch("cjob.api.app.get_settings", return_value=settings):
        return create_app()


def _requires_auth(route):
    """Whether the route depends on extract_bearer, directly or indirectly."""

    def uses_bearer(dependant):
        return dependant.call is extract_bearer or any(
            uses_bearer(d) for d in dependant.dependencies
        )

    # Mounted apps and FastAPI's built-in pages have no dependencies.
    dependant = getattr(route, "dependant", None)
    return dependant is not None and uses_bearer(dependant)


@pytest.mark.parametrize(
    "path", ["/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc"]
)
def test_api_schema_is_not_exposed(app, path):
    assert TestClient(app).get(path).status_code == 404


def test_endpoints_without_auth_match_design_doc(app):
    # docs/auth_policy.md section 7.3
    assert {route.path for route in app.routes if not _requires_auth(route)} == {
        "/v1/flavors",
        "/v1/cli/version",
        "/v1/cli/versions",
        "/v1/cli/download",
        "/healthz",
        "/metrics",
    }
