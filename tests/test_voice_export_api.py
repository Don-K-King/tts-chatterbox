"""Tests for the voice export API endpoint."""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.endpoints import voices


@pytest.fixture(autouse=True)
def check_api_health():
    """Replaces conftest.py's live-server check for this module only: the test
    drives a local TestClient. Not by switching conftest's SKIP_API_HEALTH_CHECK
    off at import - that disabled the check for the whole session, and every
    live-server test then failed with ConnectionError instead of skipping."""
    yield


def create_test_app() -> FastAPI:
    """Create a minimal FastAPI app with the voices router registered."""

    app = FastAPI()
    app.include_router(voices.base_router, prefix="/v1")
    return app


def test_voice_export_returns_zip_archive():
    """GET /v1/voices/export should return a ZIP archive with a 200 status."""

    app = create_test_app()

    with TestClient(app) as client:
        response = client.get("/v1/voices/export")

    assert response.status_code == 200
    content_type = response.headers.get("content-type", "")
    assert "application/zip" in content_type
    assert response.content, "Expected non-empty ZIP payload"
