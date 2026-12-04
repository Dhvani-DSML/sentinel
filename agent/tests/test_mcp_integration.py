"""Prove the tools genuinely run in a separate MCP server process over stdio."""
import asyncio
import json
import os
from pathlib import Path

import pytest

from sentinel.mcp_client import connect
from tests.conftest import requires_node_modules

EXPECTED_TOOLS = {"inspect_project", "list_files", "read_file", "search_codebase", "propose_file_change",
                  "list_staged_changes", "get_git_status", "git_diff", "run_build", "run_tests"}


def run(coro):
    return asyncio.run(coro)


def test_tools_listed_and_called_over_stdio(nexus_repo, tmp_path):
    async def go():
        async with connect(nexus_repo, tmp_path / "staging") as ws:
            assert set(ws.tools) == EXPECTED_TOOLS
            assert not any("shell" in t or "exec" in t or "delete" in t for t in ws.tools)
            info = await ws.call("inspect_project")
            assert info["ok"] and info["server_pid"] != os.getpid()   # different process
            assert "React" in info["framework_hints"] and "Vite" in info["framework_hints"]
            assert "src/App.jsx" in info["files"] and not any(f.startswith("node_modules") for f in info["files"])
            f = await ws.call("read_file", {"path": "src/main.jsx"})
            assert f["ok"] and "createRoot" in f["content"]
            hits = await ws.call("search_codebase", {"query": "stat-card"})
            assert hits["ok"] and any(h["path"] == "src/App.jsx" for h in hits["hits"])
            st = await ws.call("get_git_status")
            assert st["ok"] and st["clean"] and st["branch"] == "main"
            return ws.calls
    assert run(go()) == 4


@pytest.mark.parametrize("bad", ["../secret.txt", "/etc/passwd", "src/../../x", "..\\..\\x", "C:/Windows/win.ini"])
def test_traversal_rejected_by_server(nexus_repo, tmp_path, bad):
    async def go():
        async with connect(nexus_repo, tmp_path / "staging") as ws:
            r = await ws.call("read_file", {"path": bad})
            p = await ws.call("propose_file_change", {"path": bad, "content": "x", "reason": "t"})
            return r, p
    r, p = run(go())
    assert r["ok"] is False and r["error"]["code"] == "path_rejected"
    assert p["ok"] is False and p["error"]["code"] == "path_rejected"


def test_symlink_escape_rejected(nexus_repo, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("TOP SECRET", encoding="utf-8")
    os.symlink(outside, nexus_repo / "src" / "link", target_is_directory=True)

    async def go():
        async with connect(nexus_repo, tmp_path / "staging") as ws:
            r = await ws.call("read_file", {"path": "src/link/secret.txt"})
            p = await ws.call("propose_file_change", {"path": "src/link/x.css", "content": "a{}", "reason": "t"})
            return r, p
    r, p = run(go())
    assert r["ok"] is False and "symlink" in r["error"]["message"].lower()
    assert p["ok"] is False


def test_propose_only_stages_never_writes(nexus_repo, tmp_path):
    staging = tmp_path / "staging"
    before = (nexus_repo / "src/styles.css").read_text(encoding="utf-8")

    async def go():
        async with connect(nexus_repo, staging) as ws:
            return await ws.call("propose_file_change",
                                 {"path": "src/styles.css", "content": before + "\n.x{color:red}\n", "reason": "t"})
    res = run(go())
    assert res["ok"] and res["status"] == "staged" and res["policy"]["verdict"] == "allow"
    assert (nexus_repo / "src/styles.css").read_text(encoding="utf-8") == before         # repo untouched
    staged = json.loads((staging / f"{res['change_id']}.json").read_text(encoding="utf-8"))
    assert staged["path"] == "src/styles.css"


def test_staging_inside_repo_is_refused(nexus_repo):
    async def go():
        async with connect(nexus_repo, nexus_repo / ".sentinel_pending") as ws:
            await ws.call("inspect_project")
    with pytest.raises(Exception):
        run(go())


@requires_node_modules
def test_build_runs_through_mcp(nexus_repo, tmp_path):
    async def go():
        async with connect(nexus_repo, tmp_path / "staging") as ws:
            return await ws.call("run_build"), await ws.call("run_tests")
    build, tests = run(go())
    assert build["status"] == "passed", build
    assert tests["status"] == "not_applicable"
