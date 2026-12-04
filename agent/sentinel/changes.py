"""Change manager: Git safety branch, checkpoint, governed apply and rollback.

Writes happen here, in the host, never in the MCP server and never directly
from model output. Every apply re-runs the deterministic policy.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from .policy import Decision, Verdict, classify_change, normalize_rel_path

GIT_IDENTITY = ["-c", "user.name=SENTINEL", "-c", "user.email=sentinel@localhost"]


class GitSafetyError(RuntimeError):
    pass


def git(repo: Path, *args: str, check: bool = True) -> str:
    res = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, shell=False,
                         encoding="utf-8", errors="replace", timeout=60)
    if check and res.returncode != 0:
        raise GitSafetyError(f"git {' '.join(args)} failed: {res.stderr.strip()}")
    return res.stdout


@dataclass
class StagedChange:
    id: str
    path: str
    reason: str
    content: str
    is_new_file: bool
    base_sha256: str | None
    server_policy: dict
    host_policy: Decision | None = None
    status: str = "staged"          # staged | applied | blocked | rejected | deferred | denied | stale | rolled_back
    decision_note: str = ""

    @classmethod
    def load(cls, path: Path) -> "StagedChange":
        d = json.loads(path.read_text(encoding="utf-8"))
        return cls(**{k: d[k] for k in ("id", "path", "reason", "content", "is_new_file",
                                        "base_sha256", "server_policy")})

    def summary(self) -> dict:
        return {"id": self.id, "path": self.path, "reason": self.reason, "status": self.status,
                "is_new_file": self.is_new_file,
                "server_policy": self.server_policy,
                "host_policy": self.host_policy.to_dict() if self.host_policy else None,
                "note": self.decision_note}


@dataclass
class ChangeManager:
    repo: Path
    staging: Path
    run_id: str
    checkpoint: str | None = None
    branch: str | None = None
    original_branch: str | None = None
    branch_name: str | None = None      # chat sessions reuse one branch across runs
    reused_branch: bool = False
    applied: list[StagedChange] = field(default_factory=list)
    seen: set[str] = field(default_factory=set)

    # ----------------------------------------------------------------- git safety
    def prepare(self, init_git: bool = False) -> dict:
        """Ensure a clean Git tree, then create a dedicated sentinel/<run_id> branch."""
        if not (self.repo / ".git").exists():
            if not init_git:
                raise GitSafetyError(f"{self.repo} is not a Git repository. Re-run with --init-git to create "
                                     "one with a baseline commit, or point --repo at a Git checkout.")
            git(self.repo, "init", "-q")
            git(self.repo, "add", "-A")
            git(self.repo, *GIT_IDENTITY, "commit", "-q", "-m", "SENTINEL baseline")
        if not git(self.repo, "rev-parse", "--verify", "HEAD", check=False).strip():
            raise GitSafetyError("Repository has no commits; commit a baseline first.")
        dirty = git(self.repo, "status", "--porcelain=v1").strip()
        if dirty:
            raise GitSafetyError("Working tree has uncommitted changes. SENTINEL will not risk overwriting them; "
                                 "commit or stash first.\n" + dirty[:2000])
        self.original_branch = git(self.repo, "rev-parse", "--abbrev-ref", "HEAD").strip()
        self.checkpoint = git(self.repo, "rev-parse", "HEAD").strip()
        self.branch = self.branch_name or f"sentinel/{self.run_id}"
        if self.original_branch == self.branch:
            self.reused_branch = True          # continue on the session branch from its current tip
        else:
            git(self.repo, "checkout", "-q", "-b", self.branch)
        return {"original_branch": self.original_branch, "branch": self.branch, "checkpoint": self.checkpoint}

    # ----------------------------------------------------------------- staged changes
    def new_staged(self) -> list[StagedChange]:
        out = []
        for p in sorted(self.staging.glob("*.json"), key=lambda x: x.stat().st_mtime):
            if p.stem in self.seen:
                continue
            self.seen.add(p.stem)
            out.append(StagedChange.load(p))
        return out

    def _package_json(self) -> str | None:
        p = self.repo / "package.json"
        return p.read_text(encoding="utf-8", errors="replace") if p.is_file() else None

    def govern(self, change: StagedChange) -> Decision:
        """Host-side policy decision; ignores the server's (and the model's) opinion."""
        try:
            normalize_rel_path(change.path)
            target = (self.repo / change.path).resolve()
            if self.repo.resolve() not in target.parents:
                raise ValueError("escape")
        except Exception:
            change.host_policy = Decision(Verdict.DENY, "path_escape", ["Target resolves outside the repository."])
            return change.host_policy
        old = target.read_text(encoding="utf-8", errors="replace") if target.is_file() else None
        change.host_policy = classify_change(change.path, change.content, old, self._package_json())
        return change.host_policy

    def is_stale(self, change: StagedChange) -> bool:
        target = self.repo / change.path
        if change.is_new_file:
            return target.exists()
        if not target.is_file():
            return True
        current = target.read_text(encoding="utf-8", errors="replace")  # same decoding as the server
        return hashlib.sha256(current.encode()).hexdigest() != change.base_sha256

    def apply(self, change: StagedChange, *, human_approved: bool = False) -> str:
        """Re-validate, then write. Returns the resulting status."""
        if self.branch is None:
            raise GitSafetyError("prepare() must run before any change is applied.")
        decision = self.govern(change)  # always revalidate at apply time
        if decision.verdict is Verdict.DENY:
            change.status = "denied"
        elif decision.verdict is Verdict.APPROVAL and not human_approved:
            change.status = "blocked"
        elif self.is_stale(change):
            change.status = "stale"
            change.decision_note = "File changed since the proposal was staged; not applied."
        else:
            target = (self.repo / change.path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(change.content, encoding="utf-8", newline="")
            change.status = "applied"
            self.applied.append(change)
        return change.status

    # ----------------------------------------------------------------- rollback / commit
    def rollback(self) -> list[str]:
        """Restore every file this run touched to the checkpoint."""
        restored: list[str] = []
        base = self.checkpoint or "HEAD"
        for change in self.applied:
            change.status = "rolled_back"
            if change.path in restored:
                continue
            existed = subprocess.run(["git", "cat-file", "-e", f"{base}:{change.path}"], cwd=self.repo,
                                     capture_output=True, shell=False).returncode == 0
            if existed:
                git(self.repo, "checkout", base, "--", change.path)
            else:
                (self.repo / change.path).unlink(missing_ok=True)
            restored.append(change.path)
        self.applied.clear()
        return restored

    def commit(self, message: str) -> str | None:
        if not self.applied:
            return None
        git(self.repo, "add", "--", *sorted({c.path for c in self.applied}))
        if not git(self.repo, "diff", "--cached", "--name-only").strip():
            return None  # net change is empty (e.g. a fix restored the original file)
        git(self.repo, *GIT_IDENTITY, "commit", "-q", "-m", message)
        return git(self.repo, "rev-parse", "HEAD").strip()

    def cleanup_if_empty(self) -> bool:
        """If the run left no commits and no changes, return to the original branch and drop ours."""
        if not self.branch or not self.original_branch or self.original_branch == "HEAD" or self.reused_branch:
            return False
        head = git(self.repo, "rev-parse", "HEAD").strip()
        if head != self.checkpoint or git(self.repo, "status", "--porcelain=v1").strip():
            return False
        git(self.repo, "checkout", "-q", self.original_branch)
        git(self.repo, "branch", "-q", "-D", self.branch)
        return True

    def diff_stat(self) -> str:
        return git(self.repo, "diff", "--stat", self.checkpoint or "HEAD", check=False)
