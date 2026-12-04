"""SENTINEL workspace MCP server (stdio).

Exposes a small, constrained toolset over one repository. It never writes to
project files: `propose_file_change` only stages a proposal in a staging
directory outside the repository. The host applies changes after its own
policy check and, where required, explicit human approval.

Configuration (environment):
  SENTINEL_WORKSPACE  absolute path of the repository (required)
  SENTINEL_STAGING    absolute path of the staging directory (required)
"""
from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import subprocess
import sys
import uuid
from pathlib import Path

try:  # mcp >= 2.0
    from mcp.server.mcpserver import MCPServer as _Server
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP as _Server  # type: ignore

if __package__ in (None, ""):  # executed as a script by the stdio client
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sentinel.policy import PathError, classify_change, normalize_rel_path  # noqa: E402

IGNORED_DIRS = {".git", "node_modules", "dist", "build", ".next", ".venv", "venv", "__pycache__",
                ".sentinel", ".cache", "coverage"}
TEXT_SUFFIXES = {".js", ".jsx", ".ts", ".tsx", ".css", ".scss", ".html", ".json", ".md", ".txt",
                 ".yml", ".yaml", ".toml", ".py", ".svg", ".mjs", ".cjs", ".env", ".sql", ".graphql"}
MAX_READ_BYTES = 60_000
MAX_LIST = 400
MAX_SEARCH_HITS = 60
CMD_TIMEOUT = 240


def _env_path(name: str) -> Path:
    value = os.environ.get(name)
    if not value:
        raise SystemExit(f"{name} is not set; the host must pass it to the MCP server.")
    return Path(value).resolve()


ROOT = _env_path("SENTINEL_WORKSPACE")
STAGING = _env_path("SENTINEL_STAGING")
STAGING.mkdir(parents=True, exist_ok=True)
if ROOT == STAGING or ROOT in STAGING.parents:
    raise SystemExit("SENTINEL_STAGING must live outside the repository.")

server = _Server("sentinel-workspace")


# --------------------------------------------------------------------------- helpers

def ok(**data) -> dict:
    return {"ok": True, **data}


def err(code: str, message: str, **extra) -> dict:
    return {"ok": False, "error": {"code": code, "message": message, **extra}}


def resolve_in_root(rel: str, *, must_exist: bool = True) -> Path:
    """Lexical + physical containment check. Rejects traversal and symlink escapes."""
    clean = normalize_rel_path(rel)
    candidate = ROOT / clean
    # Physical check: resolve() follows every symlink in the chain (non-strict for new files).
    resolved = candidate.resolve()
    if resolved != ROOT and ROOT not in resolved.parents:
        raise PathError("Path resolves outside the workspace (symlink escape).")
    if must_exist and not candidate.exists():
        raise FileNotFoundError(clean)
    return candidate


def rel(p: Path) -> str:
    return p.relative_to(ROOT).as_posix()


def iter_files(base: Path):
    for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in IGNORED_DIRS)
        for f in sorted(filenames):
            yield Path(dirpath) / f


def run_fixed(argv: list[str], timeout: int = CMD_TIMEOUT) -> subprocess.CompletedProcess:
    """Run a fixed, host-defined argument list. Never a shell, never model-supplied argv."""
    exe = argv[0]
    if os.name == "nt" and exe in ("npm", "npx"):
        exe = exe + ".cmd"  # npm is a .cmd shim on Windows; still no shell interpolation
    return subprocess.run([exe, *argv[1:]], cwd=ROOT, capture_output=True, text=True,
                          timeout=timeout, shell=False, encoding="utf-8", errors="replace")


def tail(text: str, n: int = 6000) -> str:
    return text if len(text) <= n else "…(truncated)…\n" + text[-n:]


def read_package_json() -> str | None:
    p = ROOT / "package.json"
    return p.read_text(encoding="utf-8", errors="replace") if p.is_file() else None


# --------------------------------------------------------------------------- tools

@server.tool()
def inspect_project() -> dict:
    """Summarise the repository: framework hints, npm scripts, dependencies and a capped file list."""
    files = [rel(p) for p in iter_files(ROOT)]
    hints: list[str] = []
    scripts: dict = {}
    deps: dict = {}
    pkg = read_package_json()
    if pkg:
        hints.append("Node.js")
        try:
            data = json.loads(pkg)
            scripts = data.get("scripts", {})
            deps = {**data.get("dependencies", {}), **data.get("devDependencies", {})}
        except json.JSONDecodeError:
            hints.append("package.json is not valid JSON")
    if "react" in deps: hints.append("React")
    if "vite" in deps: hints.append("Vite")
    if "next" in deps: hints.append("Next.js")
    if any(f.endswith((".ts", ".tsx")) for f in files): hints.append("TypeScript")
    return ok(root_name=ROOT.name, framework_hints=hints, npm_scripts=scripts, dependencies=deps,
              file_count=len(files), files=files[:MAX_LIST], truncated=len(files) > MAX_LIST,
              is_git_repo=(ROOT / ".git").exists(), server_pid=os.getpid())


@server.tool()
def list_files(directory: str = ".", pattern: str = "*") -> dict:
    """List files under a repository directory (relative path). `pattern` is a glob on file names."""
    try:
        base = ROOT if directory in (".", "", "./") else resolve_in_root(directory)
    except (PathError, FileNotFoundError) as exc:
        return err("invalid_path", str(exc))
    if not base.is_dir():
        return err("not_a_directory", directory)
    out = [rel(p) for p in iter_files(base) if p.match(pattern)]
    return ok(directory=directory, files=out[:MAX_LIST], truncated=len(out) > MAX_LIST)


@server.tool()
def read_file(path: str, start_line: int = 1, max_lines: int = 400) -> dict:
    """Read a UTF-8 text file inside the repository, optionally a line window."""
    try:
        p = resolve_in_root(path)
    except PathError as exc:
        return err("path_rejected", str(exc))
    except FileNotFoundError:
        return err("not_found", f"{path} does not exist.")
    if not p.is_file():
        return err("not_a_file", path)
    if p.stat().st_size > 2_000_000:
        return err("too_large", "File is larger than 2 MB.")
    text = p.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    start = max(1, int(start_line))
    window = lines[start - 1:start - 1 + max(1, min(int(max_lines), 1500))]
    body = "\n".join(window)
    truncated = len(body.encode()) > MAX_READ_BYTES
    if truncated:
        body = body.encode()[:MAX_READ_BYTES].decode(errors="ignore")
    return ok(path=rel(p), start_line=start, end_line=start + len(window) - 1, total_lines=len(lines),
              sha256=hashlib.sha256(text.encode()).hexdigest()[:16], content=body, truncated=truncated)


@server.tool()
def search_codebase(query: str, regex: bool = False, path_glob: str = "*") -> dict:
    """Search text files for a string (or regex). Returns file, line number and the matching line."""
    if not query or len(query) > 200:
        return err("bad_query", "Query must be 1-200 characters.")
    try:
        rx = re.compile(query if regex else re.escape(query), re.IGNORECASE)
    except re.error as exc:
        return err("bad_regex", str(exc))
    hits = []
    for p in iter_files(ROOT):
        if p.suffix.lower() not in TEXT_SUFFIXES or not p.match(path_glob) or p.stat().st_size > 500_000:
            continue
        try:
            for i, line in enumerate(p.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                if rx.search(line):
                    hits.append({"path": rel(p), "line": i, "text": line.strip()[:200]})
                    if len(hits) >= MAX_SEARCH_HITS:
                        return ok(query=query, hits=hits, truncated=True)
        except OSError:
            continue
    return ok(query=query, hits=hits, truncated=False)


@server.tool()
def propose_file_change(path: str, content: str, reason: str) -> dict:
    """Stage a full-file replacement or new file. Never writes to the repository.

    Returns the policy verdict the host will enforce and a unified diff preview.
    """
    try:
        target = resolve_in_root(path, must_exist=False)
    except PathError as exc:
        return err("path_rejected", str(exc))
    clean = rel(target)
    if target.exists() and (target.is_dir() or target.is_symlink()):
        return err("invalid_target", f"{clean} is a directory or symlink.")
    old = target.read_text(encoding="utf-8", errors="replace") if target.is_file() else None
    if old == content:
        return err("no_op", "Proposed content is identical to the current file.")
    decision = classify_change(clean, content, old, read_package_json())
    diff = "".join(difflib.unified_diff((old or "").splitlines(True), content.splitlines(True),
                                        fromfile=f"a/{clean}", tofile=f"b/{clean}"))
    change_id = uuid.uuid4().hex[:12]
    record = {
        "id": change_id, "path": clean, "reason": str(reason)[:1000], "content": content,
        "is_new_file": old is None,
        "base_sha256": hashlib.sha256(old.encode()).hexdigest() if old is not None else None,
        "server_policy": decision.to_dict(),
    }
    (STAGING / f"{change_id}.json").write_text(json.dumps(record), encoding="utf-8")
    return ok(status="staged", change_id=change_id, path=clean, policy=decision.to_dict(),
              diff_preview=tail(diff, 4000),
              note="Staged only. The host re-checks policy; protected changes need explicit human approval.")


@server.tool()
def list_staged_changes() -> dict:
    """List proposals staged in this run (without content)."""
    items = []
    for p in sorted(STAGING.glob("*.json")):
        d = json.loads(p.read_text(encoding="utf-8"))
        items.append({"id": d["id"], "path": d["path"], "reason": d["reason"],
                      "policy": d["server_policy"]["verdict"]})
    return ok(changes=items)


@server.tool()
def get_git_status() -> dict:
    """Current branch and porcelain status of the repository."""
    if not (ROOT / ".git").exists():
        return err("not_git", "Repository is not a Git repository.")
    branch = run_fixed(["git", "rev-parse", "--abbrev-ref", "HEAD"], 30)
    status = run_fixed(["git", "status", "--porcelain=v1"], 30)
    return ok(branch=branch.stdout.strip(), clean=status.stdout.strip() == "",
              status=status.stdout.splitlines()[:200])


@server.tool()
def git_diff(staged_only: bool = False) -> dict:
    """Unified diff of the working tree against HEAD (or of the index if staged_only)."""
    if not (ROOT / ".git").exists():
        return err("not_git", "Repository is not a Git repository.")
    argv = ["git", "diff", "--no-color", "--cached"] if staged_only else ["git", "diff", "--no-color", "HEAD"]
    res = run_fixed(argv, 60)
    untracked = run_fixed(["git", "ls-files", "--others", "--exclude-standard"], 30).stdout.split()
    return ok(diff=tail(res.stdout, 20000), untracked=untracked[:100])


@server.tool()
def run_build() -> dict:
    """Run `npm run build` (fixed argv, no shell). Requires dependencies to already be installed."""
    pkg = read_package_json()
    if not pkg:
        return ok(status="not_applicable", message="No package.json.")
    if "build" not in json.loads(pkg).get("scripts", {}):
        return ok(status="not_applicable", message="No build script.")
    if not (ROOT / "node_modules").exists():
        return err("deps_missing", "node_modules is missing. Installing packages needs human approval; "
                                   "ask the user to run `npm install`.")
    try:
        res = run_fixed(["npm", "run", "build"])
    except subprocess.TimeoutExpired:
        return ok(status="failed", returncode=None, output="Build timed out.")
    return ok(status="passed" if res.returncode == 0 else "failed", returncode=res.returncode,
              output=tail(res.stdout + "\n" + res.stderr))


@server.tool()
def run_tests() -> dict:
    """Run `npm test` if a test script exists (fixed argv, no shell, CI=true)."""
    pkg = read_package_json()
    if not pkg or "test" not in json.loads(pkg).get("scripts", {}):
        return ok(status="not_applicable", message="No test script defined.")
    os.environ["CI"] = "true"
    try:
        res = run_fixed(["npm", "test"])
    except subprocess.TimeoutExpired:
        return ok(status="failed", returncode=None, output="Tests timed out.")
    return ok(status="passed" if res.returncode == 0 else "failed", returncode=res.returncode,
              output=tail(res.stdout + "\n" + res.stderr))


if __name__ == "__main__":
    server.run()
