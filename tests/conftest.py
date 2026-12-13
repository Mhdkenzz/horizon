import pytest
from fastapi.testclient import TestClient


@pytest.fixture(autouse=True)
def test_api_auth_defaults(monkeypatch):
    """Give legacy API tests an explicit local fixture bearer token."""
    token = "tests-only-fixture-token"
    monkeypatch.setenv("HORIZON_API_TOKEN", token)
    original_init = TestClient.__init__

    def authenticated_init(self, *args, **kwargs):
        headers = dict(kwargs.pop("headers", {}) or {})
        headers.setdefault("Authorization", f"Bearer {token}")
        kwargs["headers"] = headers
        original_init(self, *args, **kwargs)

    monkeypatch.setattr(TestClient, "__init__", authenticated_init)
    return token
