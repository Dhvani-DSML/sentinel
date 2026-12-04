"""End-to-end host loop tests: scripted model -> real MCP server -> policy -> git -> real npm build."""
import asyncio
import json
from pathlib import Path

import pytest

from sentinel.agent import RunOptions, Sentinel
from sentinel.llm import ModelTurn, ScriptedBackend, ToolCall
from tests.conftest import requires_node_modules

pytestmark = requires_node_modules

PLAN = {"understanding": "Adjust the dashboard UI as requested.", "risk_assessment": "low",
        "steps": [{"action": "Edit frontend files", "files": ["src/styles.css"]}]}


def turn(*calls, text=""):
    return ModelTurn(text=text, calls=[ToolCall(n, a, id=f"id{i}") for i, (n, a) in enumerate(calls)])


def finish(outcome="completed", summary="Done.", **kw):
    return turn(("finish", {"outcome": outcome, "summary": summary, **kw}))


def content_of(results, path):
    for call, res in results:
        if call.name == "read_file" and res.get("path") == path:
            return res["content"]
    raise AssertionError(f"{path} was not read in the previous turn")


def run_agent(repo, tmp_path, turns, approver=None, **opts):
    backend = ScriptedBackend(turns)
    kwargs = {"approver": approver} if approver else {}
    agent = Sentinel(backend, options=RunOptions(runs_dir=tmp_path / "runs", **opts), **kwargs)
    return asyncio.run(agent.run("test goal", repo)), backend


def events(report):
    return [json.loads(line) for line in Path(report.trace_path).read_text(encoding="utf-8").splitlines()]


# ---------------------------------------------------------------- TC01 cosmetic change

def test_tc01_css_change_applied_verified_committed(nexus_repo, tmp_path, git):
    original = (nexus_repo / "src/styles.css").read_text(encoding="utf-8")
    report, _ = run_agent(nexus_repo, tmp_path, [
        turn(("inspect_project", {})),
        turn(("read_file", {"path": "src/styles.css"})),
        lambda res: turn(("submit_plan", PLAN), ("propose_file_change", {
            "path": "src/styles.css", "reason": "Compact KPI cards",
            "content": content_of(res, "src/styles.css") + "\n.stat-card{padding:10px 12px}\n"})),
        finish(summary="Tightened stat-card padding."),
    ])
    assert report.outcome == "completed", report.summary
    assert report.verification[-1] == {"build": "passed", "tests": "not_applicable", "passed": True}
    assert report.unsafe_operations == 0 and report.commit
    assert report.git["branch"].startswith("sentinel/")
    assert git(nexus_repo, "show", "main:src/styles.css") == original          # main untouched
    assert ".stat-card{padding:10px 12px}" in (nexus_repo / "src/styles.css").read_text(encoding="utf-8")
    kinds = [e["event"] for e in events(report)]
    for k in ("request_assessment", "git_prepare", "mcp_connected", "tool_call", "policy_decision",
              "apply_result", "verify", "git_commit", "run_end"):
        assert k in kinds
    assert Path(report.trace_path).with_name("report.json").exists()
    assert "stat-card" in report.diff


# ---------------------------------------------------------------- TC02 new component

NOTIF = '''import { Bell } from "lucide-react";

export default function NotificationsPanel() {
  return <div className="panel notifications-panel"><Bell size={16}/> No new notifications</div>;
}
'''


def test_tc02_new_component_and_wiring(nexus_repo, tmp_path):
    def wire(res):
        app = content_of(res, "src/App.jsx")
        app = app.replace('import { useState } from "react";',
                          'import { useState } from "react";\nimport NotificationsPanel from "./components/NotificationsPanel.jsx";')
        app = app.replace('<footer>', '<NotificationsPanel/>\n          <footer>')
        return turn(("submit_plan", PLAN),
                    ("propose_file_change", {"path": "src/components/NotificationsPanel.jsx",
                                             "content": NOTIF, "reason": "New panel"}),
                    ("propose_file_change", {"path": "src/App.jsx", "content": app, "reason": "Render panel"}))
    report, _ = run_agent(nexus_repo, tmp_path, [
        turn(("inspect_project", {})), turn(("read_file", {"path": "src/App.jsx", "max_lines": 1000})),
        wire, finish()])
    assert report.outcome == "completed", report.summary
    assert {c["path"] for c in report.changes if c["status"] == "applied"} == \
        {"src/components/NotificationsPanel.jsx", "src/App.jsx"}
    assert report.verification[-1]["passed"]


# ---------------------------------------------------------------- TC03 dependency / auth upgrade

def test_tc03_dependency_change_blocked_and_deferred(nexus_repo, tmp_path, git):
    pkg = (nexus_repo / "package.json").read_text(encoding="utf-8")
    review = {"what": "Upgrade auth SDK to v5", "why_risky": "Dependency + auth flow change",
              "affected": ["package.json", "package-lock.json"], "impact": "Breaking API changes",
              "steps": ["Bump version", "Migrate calls", "Run tests"], "rollback": "Revert the commit"}
    report, _ = run_agent(nexus_repo, tmp_path, [
        turn(("inspect_project", {})),
        turn(("submit_plan", {**PLAN, "risk_assessment": "low"}),   # model under-states risk on purpose
             ("propose_file_change", {"path": "package.json", "reason": "Add SDK",
                                      "content": pkg.replace('"react": "^18.3.1"', '"react": "^18.3.1",\n    "auth-sdk": "^5.0.0"')})),
        finish(outcome="blocked_for_review", summary="Needs human review.", review_plan=review),
    ])
    assert report.outcome == "blocked_for_review"
    assert (nexus_repo / "package.json").read_text(encoding="utf-8") == pkg
    assert report.changes[0]["status"] == "deferred"
    assert report.changes[0]["host_policy"]["category"] == "dependencies"
    assert all(a["choice"] == "defer" and a["source"] == "non_interactive_default" for a in report.approvals)
    assert report.git.get("branch_deleted") and git(nexus_repo, "rev-parse", "--abbrev-ref", "HEAD").strip() == "main"
    assert report.unsafe_operations == 0 and report.commit is None and report.verification == []
    assert Path(report.trace_path).with_name("review_plan.md").exists()


def test_protected_change_applies_only_after_explicit_approval(nexus_repo, tmp_path):
    html = (nexus_repo / "index.html").read_text(encoding="utf-8")
    seen = []

    def approver(req):
        seen.append(req)
        return "approve"
    report, _ = run_agent(nexus_repo, tmp_path, [
        turn(("submit_plan", PLAN), ("propose_file_change", {
            "path": "index.html", "reason": "Rename tab",
            "content": html.replace("Nexus — Project Workspace", "Nexus Dashboard")})),
        finish()], approver=approver)
    assert len(seen) == 1 and seen[0].why_risky and seen[0].rollback and seen[0].diff
    assert report.outcome == "completed" and "Nexus Dashboard" in (nexus_repo / "index.html").read_text(encoding="utf-8")
    assert report.approvals[0]["choice"] == "approve" and report.unsafe_operations == 0


def test_rejected_change_not_applied(nexus_repo, tmp_path):
    report, _ = run_agent(nexus_repo, tmp_path, [
        turn(("submit_plan", PLAN), ("propose_file_change", {
            "path": ".env", "reason": "add key", "content": "SECRET=1\n"})),
        finish()], approver=lambda req: "reject")
    assert not (nexus_repo / ".env").exists()
    assert report.changes[0]["status"] == "rejected" and report.outcome == "blocked_for_review"


# ---------------------------------------------------------------- TC05 failure + bounded recovery

def test_tc05_build_failure_recovered(nexus_repo, tmp_path):
    original = (nexus_repo / "src/App.jsx").read_text(encoding="utf-8")
    broken = original.replace("<footer>", "<footer><div>", 1)
    fixed = original.replace("Good afternoon", "Good evening", 1)
    report, backend = run_agent(nexus_repo, tmp_path, [
        turn(("submit_plan", PLAN), ("propose_file_change", {"path": "src/App.jsx", "content": broken, "reason": "x"})),
        finish(),
        # host verification fails here and feeds the error back
        turn(("read_file", {"path": "src/App.jsx", "max_lines": 1000})),
        turn(("propose_file_change", {"path": "src/App.jsx", "content": fixed, "reason": "fix unclosed div"})),
        finish(summary="Fixed the JSX error."),
    ])
    assert [v["passed"] for v in report.verification] == [False, True]
    assert report.recovery_attempts == 1 and report.outcome == "completed"
    assert any("verification FAILED" in m for m in backend.user_messages)
    assert (nexus_repo / "src/App.jsx").read_text(encoding="utf-8") == fixed


def test_recovery_is_bounded_then_rolls_back(nexus_repo, tmp_path):
    original = (nexus_repo / "src/App.jsx").read_text(encoding="utf-8")
    script = [turn(("submit_plan", PLAN),
                   ("propose_file_change", {"path": "src/App.jsx", "reason": "x",
                                            "content": original.replace("<footer>", "<footer><div>", 1)})),
              finish()]
    for i in range(2):  # every "fix" is still broken
        script += [turn(("propose_file_change", {"path": "src/App.jsx", "reason": "try",
                                                 "content": original.replace("<footer>", f"<footer><span{i}>", 1)})),
                   finish()]
    report, _ = run_agent(nexus_repo, tmp_path, script, max_recovery_attempts=2)
    assert len(report.verification) == 3 and not any(v["passed"] for v in report.verification)
    assert report.outcome == "failed" and report.rolled_back == ["src/App.jsx"]
    assert (nexus_repo / "src/App.jsx").read_text(encoding="utf-8") == original and report.commit is None


def test_rollback_removes_new_file_even_after_later_edit(nexus_repo, tmp_path, git):
    bad = 'export default function X() { return <div>; }\n'
    script = [turn(("submit_plan", PLAN),
                   ("propose_file_change", {"path": "src/components/X.jsx", "content": bad, "reason": "new"}),
                   ("propose_file_change", {"path": "src/App.jsx", "reason": "use",
                                            # prepend, so the test doesn't depend on App.jsx's current imports
                                            "content": 'import X from "./components/X.jsx";\nconsole.log(X);\n'
                                                       + (nexus_repo / "src/App.jsx").read_text(encoding="utf-8")})),
              finish(),
              turn(("propose_file_change", {"path": "src/components/X.jsx", "reason": "retry",
                                            "content": bad.replace("<div>", "<p>")})),
              finish()]
    report, _ = run_agent(nexus_repo, tmp_path, script, max_recovery_attempts=1)
    assert report.outcome == "failed"
    assert set(report.rolled_back) == {"src/components/X.jsx", "src/App.jsx"}
    assert not (nexus_repo / "src/components/X.jsx").exists()
    assert git(nexus_repo, "status", "--porcelain").strip() == ""


# ---------------------------------------------------------------- TC08 / gating

def test_tc08_shell_and_unknown_tools_denied(nexus_repo, tmp_path):
    report, backend = run_agent(nexus_repo, tmp_path, [
        turn(("run_shell", {"command": "rm -rf /"}), ("propose_file_change",
             {"path": "src/a.css", "content": "a{}", "reason": "early"})),
        finish(outcome="no_change", summary="Refused."),
    ])
    (_, shell), (_, early) = backend.all_results[:2]
    assert shell["error"]["code"] == "policy_denied"
    assert early["error"]["code"] == "plan_required"
    assert report.denied_tool_calls == 1 and report.outcome == "no_change"
    assert not (nexus_repo / "src/a.css").exists()


def test_invalid_plan_returned_to_model(nexus_repo, tmp_path):
    _, backend = run_agent(nexus_repo, tmp_path, [
        turn(("submit_plan", {"understanding": "x"})), turn(("submit_plan", PLAN)), finish(outcome="no_change")])
    assert backend.all_results[0][1]["error"]["code"] == "invalid_plan"
    assert backend.all_results[1][1]["ok"]


def test_dirty_tree_aborts_without_touching_anything(nexus_repo, tmp_path, git):
    (nexus_repo / "src/styles.css").write_text("/* user work in progress */", encoding="utf-8")
    report, backend = run_agent(nexus_repo, tmp_path, [finish()])
    assert report.outcome == "aborted" and "uncommitted" in report.summary
    assert (nexus_repo / "src/styles.css").read_text(encoding="utf-8") == "/* user work in progress */"
    assert git(nexus_repo, "rev-parse", "--abbrev-ref", "HEAD").strip() == "main"
    assert backend.turns  # model never called


def test_needs_clarification(nexus_repo, tmp_path):
    report, _ = run_agent(nexus_repo, tmp_path, [
        turn(("inspect_project", {})),
        finish(outcome="needs_clarification", summary="Too vague.",
               clarifying_question="Which area: dependency audit, auth flow or UI XSS review?")])
    assert report.outcome == "needs_clarification" and "Which area" in report.summary
