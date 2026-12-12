import asyncio
from pathlib import Path

import pytest

from horizon.coding import CodingTools, sandbox_profile
from test_ade import bubblewrap  # noqa: F401  (fixture)


def verify(workspace, command, sandbox):
    return asyncio.run(CodingTools(workspace, command, 30, sandbox=sandbox).execute("run_verification", {"criteria": []}))


def test_profile_validation_rejects_private_and_broad_mounts(tmp_path):
    assert sandbox_profile(None) == {}
    assert sandbox_profile({"workspace": "read_only"}) == {}
    assert sandbox_profile({"workspace": "scratch", "mounts": [str(tmp_path)], "memory_mb": 512}) == {
        "workspace": "scratch", "mounts": [str(tmp_path.resolve())], "memory_mb": 512}
    home = Path.home()
    for bad in ({"workspace": "rw"}, {"mounts": "/opt"}, {"mounts": ["relative"]}, {"mounts": ["/"]},
                {"mounts": [str(home)]}, {"mounts": ["/usr/lib"]}, {"mounts": [str(tmp_path / "missing")]},
                {"memory_mb": 1}, {"cpu_seconds": True}, {"network": True}, {"mounts": ["/proc"]}):
        with pytest.raises(ValueError):
            sandbox_profile(bad)
    secret = tmp_path / ".env.d"
    secret.mkdir()
    with pytest.raises(ValueError, match="private"):
        sandbox_profile({"mounts": [str(secret)]})
    data = tmp_path / "data"
    data.mkdir()
    with pytest.raises(ValueError, match="private"):
        sandbox_profile({"mounts": [str(data / ".")]}, private_roots=(data,))


def test_read_only_workspace_rejects_build_output(tmp_path, bubblewrap):  # noqa: F811
    result = verify(tmp_path, ["/usr/bin/sh", "-c", "mkdir build && echo ok > build/out"], {})
    assert result["returncode"] != 0 and not (tmp_path / "build").exists()


def test_scratch_workspace_allows_build_output_without_touching_the_worktree(tmp_path, bubblewrap):  # noqa: F811
    (tmp_path / "src.txt").write_text("source")
    result = verify(tmp_path, ["/usr/bin/sh", "-c", "mkdir build && cat src.txt > build/out && cat build/out"],
                    {"workspace": "scratch"})
    assert result["returncode"] == 0 and result["stdout"].strip() == "source", result
    assert not (tmp_path / "build").exists() and result["sandbox"] == {"workspace": "scratch"}


def test_mounts_are_visible_read_only(tmp_path, bubblewrap):  # noqa: F811
    deps = tmp_path / "deps"
    deps.mkdir()
    (deps / "lib.txt").write_text("dependency")
    work = tmp_path / "work"
    work.mkdir()
    profile = sandbox_profile({"mounts": [str(deps)]})
    path = profile["mounts"][0]
    readable = verify(work, ["/usr/bin/cat", f"{path}/lib.txt"], profile)
    assert readable["returncode"] == 0 and readable["stdout"] == "dependency"
    writable = verify(work, ["/usr/bin/sh", "-c", f"echo x > {path}/new.txt"], profile)
    assert writable["returncode"] != 0 and not (deps / "new.txt").exists()
    hidden = verify(work, ["/usr/bin/cat", f"{path}/lib.txt"], {})
    assert hidden["returncode"] != 0


def test_file_size_limit_stops_oversized_output(tmp_path, bubblewrap):  # noqa: F811
    result = verify(tmp_path, ["/usr/bin/sh", "-c", "head -c 3000000 /dev/zero > /tmp/big"],
                    {"workspace": "scratch", "file_mb": 1})
    assert result["returncode"] != 0


def test_sandbox_changes_verification_identity_but_not_legacy_ids():
    from horizon.runtime import Runtime
    plain = Runtime._verification_identity("repo", ["true"])
    assert plain == Runtime._verification_identity("repo", ["true"], {})
    assert plain != Runtime._verification_identity("repo", ["true"], {"workspace": "scratch"})


def test_sandbox_only_for_coding_runs(tmp_path):
    from fastapi.testclient import TestClient
    from test_ade import ScriptedProvider, application, text
    with TestClient(application(tmp_path, ScriptedProvider(lambda *_: text())), base_url="http://127.0.0.1") as client:
        thread = client.post("/api/conversations", json={}).json()["conversation"]["id"]
        response = client.post(f"/api/conversations/{thread}/runs", json={
            "content": "Do it.", "sandbox": {"workspace": "scratch"}})
        assert response.status_code in (409, 422) and "coding" in response.text
