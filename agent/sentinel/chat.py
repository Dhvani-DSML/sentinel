"""Conversational mode: many requests, one branch, shared memory.

Every message is executed as a normal SENTINEL run (plan -> policy gate -> approval -> verify ->
commit), so chat mode inherits every safety property of `sentinel run`. What it adds:

* one session branch (`sentinel/chat-<id>`): each successful request is one commit on top of the last;
* a short conversation summary passed to the model as background, so follow-ups like
  "make it blue" or answers to a clarifying question work;
* helpers for /undo, /diff and /status.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Callable

from .agent import Approver, RunOptions, RunReport, Sentinel, deny_all_approver
from .changes import git
from .llm import ModelBackend

MAX_CONTEXT_TURNS = 8


@dataclass
class Turn:
    message: str
    goal: str
    outcome: str
    summary: str
    files: list[str] = field(default_factory=list)
    commit: str | None = None
    question: str | None = None


class ChatSession:
    def __init__(self, repo: Path, backend: ModelBackend, approver: Approver = deny_all_approver,
                 options: RunOptions | None = None, ui: Callable[[str, dict], None] | None = None,
                 session_id: str | None = None):
        self.repo = repo.resolve()
        self.backend = backend
        self.approver = approver
        self.base_opts = options or RunOptions()
        self.ui = ui
        self.session_id = session_id or datetime.now().strftime("%Y%m%d-%H%M%S")
        self.branch = f"sentinel/chat-{self.session_id}"
        self.turns: list[Turn] = []
        self.commits: list[str] = []
        self.start_branch: str | None = None
        self.start_commit: str | None = None

    # ------------------------------------------------------------------ conversation
    @property
    def pending_question(self) -> Turn | None:
        last = self.turns[-1] if self.turns else None
        return last if last and last.outcome == "needs_clarification" and last.question else None

    def goal_for(self, message: str) -> str:
        """Turn a chat message into a goal; an answer to a clarifying question is merged with the original ask."""
        pending = self.pending_question
        if pending:
            return f"{pending.goal}\nClarification from the user (answering \"{pending.question}\"): {message}"
        return message

    def context(self) -> str:
        lines = []
        for i, t in enumerate(self.turns[-MAX_CONTEXT_TURNS:], 1):
            line = f"{i}. User asked: {t.message!r} -> {t.outcome}: {t.summary[:300]}"
            if t.files:
                line += f" | files: {', '.join(t.files)}"
            line += f" | {'committed ' + t.commit[:10] if t.commit else 'nothing committed'}"
            if t.question:
                line += f" | you asked the user: {t.question!r}"
            lines.append(line)
        return "\n".join(lines)

    async def send(self, message: str) -> RunReport:
        if self.start_commit is None and (self.repo / ".git").exists():
            self._remember_start()
        goal = self.goal_for(message)
        opts = replace(self.base_opts, branch_name=self.branch, context=self.context())
        report = await Sentinel(self.backend, self.approver, opts, self.ui).run(goal, self.repo)
        if self.start_commit is None and report.git.get("checkpoint"):
            self.start_branch = report.git.get("original_branch")
            self.start_commit = report.git["checkpoint"]
        if self.base_opts.init_git:
            self.base_opts = replace(self.base_opts, init_git=False)   # only ever needed once
        if report.commit:
            self.commits.append(report.commit)
        files = sorted({c["path"] for c in report.changes if c.get("status") == "applied"})
        question = (report.final or {}).get("clarifying_question") if report.outcome == "needs_clarification" else None
        self.turns.append(Turn(message, goal, report.outcome, report.summary, files, report.commit, question))
        return report

    def _remember_start(self) -> None:
        head = git(self.repo, "rev-parse", "--abbrev-ref", "HEAD", check=False).strip()
        if head and head != self.branch:
            self.start_branch = head
            self.start_commit = git(self.repo, "rev-parse", "HEAD", check=False).strip() or None

    # ------------------------------------------------------------------ git helpers
    def current_branch(self) -> str:
        return git(self.repo, "rev-parse", "--abbrev-ref", "HEAD", check=False).strip()

    def diff(self) -> str:
        if not self.start_commit or self.current_branch() != self.branch:
            return ""
        return git(self.repo, "diff", f"{self.start_commit}..HEAD", check=False)

    def diff_stat(self) -> str:
        if not self.start_commit or self.current_branch() != self.branch:
            return ""
        return git(self.repo, "diff", "--stat", f"{self.start_commit}..HEAD", check=False).strip()

    def undo(self) -> str:
        """Drop the most recent commit this session made, if it is still the branch tip."""
        if not self.commits:
            return "Nothing to undo: this session has not committed anything."
        if self.current_branch() != self.branch:
            return f"Not on the session branch {self.branch}; switch back to it to undo."
        last = self.commits[-1]
        if git(self.repo, "rev-parse", "HEAD").strip() != last:
            return "The branch tip is not SENTINEL's last commit (it was changed outside the chat); not undoing."
        if git(self.repo, "status", "--porcelain=v1").strip():
            return "Working tree has uncommitted changes; commit or stash them before undoing."
        git(self.repo, "reset", "-q", "--hard", f"{last}~1")
        self.commits.pop()
        for t in reversed(self.turns):
            if t.commit == last:
                t.outcome, t.summary, t.commit = "undone", f"(undone by the user) {t.summary}", None
                break
        return f"Undid commit {last[:10]}."

    def discard_uncommitted(self) -> None:
        """After an interrupted run: restore the session branch to its last commit.

        Safe because every run starts from a clean tree (prepare() refuses otherwise), so anything
        uncommitted here was written by the interrupted run. Ignored files (node_modules) are kept.
        """
        if self.current_branch() == self.branch:
            git(self.repo, "checkout", "-q", "--", ".", check=False)
            git(self.repo, "clean", "-q", "-fd", check=False)


def parse_tool_command(message: str) -> tuple[str | None, dict]:
    """Parse '/tool NAME key=value key="value with spaces"' into (name, args). '/tools' -> (None, {})."""
    import json
    import shlex

    try:
        parts = shlex.split(message, posix=True)
    except ValueError:            # unbalanced quotes: fall back to whitespace split
        parts = message.split()
    parts = parts[1:]             # drop /tool or /tools
    name, args = None, {}
    for part in parts:
        if "=" in part:
            k, v = part.split("=", 1)
            try:
                args[k] = json.loads(v)
            except json.JSONDecodeError:
                args[k] = v
        elif name is None:
            name = part
    return name, args
