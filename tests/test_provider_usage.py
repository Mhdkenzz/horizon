import asyncio
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from horizon.api import create_app
from horizon.providers import ProviderError

PATH = "/api/providers/usage"
RESET = "2026-12-30T12:34:56+00:00"


@pytest.fixture
def usage_client(tmp_path, monkeypatch):
    # Exercise the actual subprocess without using a real credential or calling a provider.
    script = tmp_path / "hermes"
    fixture = tmp_path / "hermes-output.json"
    script.write_text(f"#!{sys.executable}\n"
                      "import os, sys\n"
                      "from pathlib import Path\n"
                      "assert sys.argv[1:] == ['usage', '--provider', 'anthropic', '--json']\n"
                      "assert 'OPENAI_API_KEY' not in os.environ\n"
                      f"print(Path({str(fixture)!r}).read_text())\n")
    script.chmod(0o700)
    monkeypatch.setenv("HORIZON_HERMES_BIN", str(script))
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-not-a-real-key")

    class Codex:
        gate = None

        async def usage(self):
            if self.gate:
                started, release = self.gate
                started.set()
                assert await asyncio.to_thread(release.wait, 5)
            if isinstance(self.windows, Exception):
                raise self.windows
            return self.windows

        async def close(self):
            pass

    codex = Codex()
    codex.windows = []
    app = create_app(tmp_path / "usage.sqlite3", tmp_path / "workspace",
                     registry=SimpleNamespace(codex=codex), runtime=SimpleNamespace())
    with TestClient(app, base_url="http://127.0.0.1:8787") as client:
        yield client, fixture, codex


def claude_payload(*windows):
    return {"provider": "anthropic", "windows": windows, "details": ["fixture@example.invalid"],
            "access_token": "fixture-not-a-real-token", "unavailable_reason": None}


def test_usage_reads_only_account_windows_and_returns_fresh_sanitized_data(usage_client):
    client, fixture, codex = usage_client
    fixture.write_text(json.dumps(claude_payload(
        {"label": "Current week", "used_percent": 81.25, "resets_at": "2027-01-02T00:00:00Z"},
        {"label": "Opus week", "used_percent": 99, "resets_at": RESET},
        {"label": "Current session", "used_percent": 0, "resets_at": "2026-12-30T16:34:56+04:00"})))
    codex.windows = [{"duration_minutes": 10080, "used_percent": 12, "resets_at": 1798848000, "account": "private"},
                     {"duration_minutes": 300, "used_percent": 44, "resets_at": 1798634096}]
    response = client.post(PATH)
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert response.json() == {
        "claude": {"windows": [{"duration_minutes": 300, "used_percent": 0, "resets_at": RESET},
                               {"duration_minutes": 10080, "used_percent": 81.25, "resets_at": "2027-01-02T00:00:00+00:00"}], "error": None},
        "codex": {"windows": [{"duration_minutes": 300, "used_percent": 44, "resets_at": RESET},
                              {"duration_minutes": 10080, "used_percent": 12, "resets_at": "2027-01-02T00:00:00+00:00"}], "error": None},
    }
    codex.windows[1]["used_percent"] = 52
    fixture.write_text(json.dumps(claude_payload({"label": "Current session", "used_percent": 3, "resets_at": RESET})))
    refreshed = client.post(PATH).json()
    assert refreshed["claude"]["windows"][0]["used_percent"] == 3
    assert refreshed["codex"]["windows"][0]["used_percent"] == 52


def test_invalid_windows_do_not_hide_a_healthy_provider_or_expose_cli_errors(usage_client):
    client, fixture, codex = usage_client
    fixture.write_text(json.dumps(claude_payload(
        {"label": "Current session", "used_percent": float("nan"), "resets_at": RESET},
        {"label": "Current week", "used_percent": 12, "resets_at": "fixture@example.invalid"})))
    codex.windows = ProviderError("fixture@example.invalid: fixture-not-a-real-token")
    response = client.post(PATH)
    assert response.status_code == 200
    assert response.json()["claude"] == {"windows": [{"duration_minutes": 10080, "used_percent": 12, "resets_at": None}], "error": None}
    assert response.json()["codex"]["windows"] == []
    assert "Codex" in response.json()["codex"]["error"]
    assert "fixture" not in response.text


@pytest.mark.parametrize("stdout", ["not JSON", "[]", '{"provider":"anthropic","windows":null}',
                                    '{"provider":"anthropic","unavailable_reason":"fixture-private"}'])
def test_unreadable_hermes_output_is_explicit(usage_client, stdout):
    client, fixture, _ = usage_client
    fixture.write_text(stdout)
    response = client.post(PATH)
    assert response.status_code == 200
    assert response.json()["claude"]["windows"] == []
    assert "Hermes" in response.json()["claude"]["error"]
    assert "fixture-private" not in response.text


def test_missing_hermes_is_reported_without_reading_its_credentials(usage_client, monkeypatch, tmp_path):
    client, _, _ = usage_client
    monkeypatch.setenv("HORIZON_HERMES_BIN", str(tmp_path / "missing-hermes"))
    assert client.post(PATH).json()["claude"] == {"windows": [], "error": "Hermes CLI was not found on the Horizon server."}


def test_usage_cannot_be_triggered_by_a_cross_origin_post(usage_client):
    client, _, _ = usage_client
    assert client.post(PATH, headers={"Origin": "https://example.invalid"}).status_code == 403


def test_one_refresh_can_run_at_a_time(usage_client):
    client, fixture, codex = usage_client
    fixture.write_text(json.dumps(claude_payload()))
    started, release = codex.gate = Event(), Event()
    with ThreadPoolExecutor() as pool:
        first = pool.submit(client.post, PATH)
        try:
            assert started.wait(5)
            assert client.post(PATH).status_code == 429
        finally:
            release.set()
    assert first.result().status_code == 200


def test_hermes_timeout_does_not_hide_codex(usage_client, monkeypatch, tmp_path):
    client, _, codex = usage_client
    executable = tmp_path / "hermes"
    executable.write_text(f"#!{sys.executable}\nfrom time import sleep\nsleep(10)\n")
    monkeypatch.setattr("horizon.provider_usage.CLAUDE_TIMEOUT", .2)
    codex.windows = [{"duration_minutes": 300, "used_percent": 0}]
    result = client.post(PATH).json()
    assert result["claude"] == {"windows": [], "error": "Hermes did not respond in time. Try refreshing."}
    assert result["codex"]["windows"] == [{"duration_minutes": 300, "used_percent": 0, "resets_at": None}]
