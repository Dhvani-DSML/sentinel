"""Chat mode: several requests on one branch, with memory, clarification and undo.

Real MCP server, real Git, real npm build; only the model is scripted.
"""
import asyncio

from sentinel.agent import RunOptions
from sentinel.chat import ChatSession
from sentinel.llm import ScriptedBackend
from tests.conftest import requires_node_modules
from tests.test_agent_loop import PLAN, content_of, finish, turn

pytestmark = requires_node_modules


def css_edit(snippet):
    """Read styles.css, then plan + stage an appended rule, then finish."""
    return [
        turn(("read_file", {"path": "src/styles.css"})),
        lambda res: turn(("submit_plan", PLAN), ("propose_file_change", {
            "path": "src/styles.css", "reason": "requested style tweak",
            "content": content_of(res, "src/styles.css") + snippet})),
        finish(summary=f"Added {snippet.strip()}"),
    ]


def make_session(repo, tmp_path, turns):
    backend = ScriptedBackend(turns)
    session = ChatSession(repo, backend, options=RunOptions(runs_dir=tmp_path / "runs"), session_id="t1")
    return session, backend


def test_chat_stacks_commits_on_one_branch_and_remembers(nexus_repo, tmp_path, git):
    session, backend = make_session(nexus_repo, tmp_path, [
        *css_edit("\n.stat-card{padding:8px}\n"),
        *css_edit("\n.stat-card{background:#0b1220}\n"),
    ])
    r1 = asyncio.run(session.send("make the cards compact"))
    assert r1.outcome == "completed" and r1.commit
    assert git(nexus_repo, "rev-parse", "--abbrev-ref", "HEAD").strip() == "sentinel/chat-t1"

    r2 = asyncio.run(session.send("now make them darker"))
    assert r2.outcome == "completed" and r2.commit
    # same branch, second commit on top of the first
    assert r2.git["branch"] == "sentinel/chat-t1" and r2.git["checkpoint"] == r1.commit
    assert git(nexus_repo, "rev-parse", "HEAD~1").strip() == r1.commit
    css = (nexus_repo / "src/styles.css").read_text(encoding="utf-8")
    assert ".stat-card{padding:8px}" in css and ".stat-card{background:#0b1220}" in css
    # the second run was told about the first
    assert "make the cards compact" in backend.user and "src/styles.css" in backend.user
    assert git(nexus_repo, "show", "main:src/styles.css") == git(nexus_repo, "show", f"{session.start_commit}:src/styles.css")
    assert "src/styles.css" in session.diff_stat() and len(session.commits) == 2


def test_chat_clarification_answer_is_merged_into_goal(nexus_repo, tmp_path):
    session, backend = make_session(nexus_repo, tmp_path, [
        turn(("inspect_project", {})),
        finish("needs_clarification", "Which part should change?",
               clarifying_question="Which part should change: sidebar or cards?"),
        *css_edit("\n.sidebar{background:#000}\n"),
    ])
    r1 = asyncio.run(session.send("make it better"))
    assert r1.outcome == "needs_clarification"
    assert session.pending_question is not None
    # a clarification-only run must not leave a branch behind
    assert session.current_branch() == "main"

    r2 = asyncio.run(session.send("the sidebar"))
    assert r2.outcome == "completed", r2.summary
    assert "make it better" in r2.goal and "the sidebar" in r2.goal
    assert session.pending_question is None


def test_chat_undo_drops_only_its_last_commit(nexus_repo, tmp_path, git):
    session, _ = make_session(nexus_repo, tmp_path, [
        *css_edit("\n.a{color:red}\n"),
        *css_edit("\n.b{color:blue}\n"),
    ])
    r1 = asyncio.run(session.send("first"))
    asyncio.run(session.send("second"))
    assert "Undid" in session.undo()
    assert git(nexus_repo, "rev-parse", "HEAD").strip() == r1.commit
    css = (nexus_repo / "src/styles.css").read_text(encoding="utf-8")
    assert ".a{color:red}" in css and ".b{color:blue}" not in css
    assert session.turns[-1].outcome == "undone"
    assert "Undid" in session.undo()
    assert "Nothing to undo" in session.undo()
    assert git(nexus_repo, "rev-parse", "HEAD").strip() == session.start_commit


def test_chat_protected_change_still_needs_approval(nexus_repo, tmp_path):
    html_plan = {**PLAN, "steps": [{"action": "edit title", "files": ["index.html"]}]}
    session, _ = make_session(nexus_repo, tmp_path, [
        turn(("read_file", {"path": "index.html"})),
        lambda res: turn(("submit_plan", html_plan), ("propose_file_change", {
            "path": "index.html", "reason": "title",
            "content": content_of(res, "index.html").replace("<title>", "<title>X ")})),
        finish(summary="Changed title."),
    ])
    before = (nexus_repo / "index.html").read_text(encoding="utf-8")
    report = asyncio.run(session.send("change the tab title"))   # default approver defers
    assert report.commit is None
    assert (nexus_repo / "index.html").read_text(encoding="utf-8") == before
    assert any(c["status"] != "applied" for c in report.changes)


def test_parse_tool_command():
    from sentinel.chat import parse_tool_command
    assert parse_tool_command("/tools") == (None, {})
    assert parse_tool_command("/tool read_file path=src/App.jsx max_lines=20") == (
        "read_file", {"path": "src/App.jsx", "max_lines": 20})
    assert parse_tool_command('/tool search_codebase query="Create new" regex=false') == (
        "search_codebase", {"query": "Create new", "regex": False})
    assert parse_tool_command("/tool get_git_status") == ("get_git_status", {})
