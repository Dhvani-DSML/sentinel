"""Deterministic policy engine for SENTINEL.

This module is the final authority on what the agent may do. The LLM can
suggest a risk level, but nothing in here reads or trusts that suggestion.
Every decision is a pure function of (action, path, content, package.json).
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from enum import Enum
from pathlib import PurePosixPath


class Verdict(str, Enum):
    ALLOW = "allow"          # may proceed autonomously in the isolated branch
    APPROVAL = "approval"    # needs an explicit human decision
    DENY = "deny"            # never executed, not even with approval


@dataclass
class Decision:
    verdict: Verdict
    category: str
    reasons: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"verdict": self.verdict.value, "category": self.category, "reasons": self.reasons}


# --------------------------------------------------------------------------- actions

READ_ONLY_TOOLS = {
    "inspect_project", "list_files", "read_file", "search_codebase",
    "get_git_status", "git_diff", "list_staged_changes",
}
VERIFY_TOOLS = {"run_build", "run_tests"}       # fixed argv, no user input
STAGING_TOOLS = {"propose_file_change"}          # stages only; host applies later
HOST_TOOLS = {"submit_plan", "finish"}           # handled inside the host process


def check_tool_call(name: str, exposed_tools: set[str]) -> Decision:
    """Decide whether the model may invoke a tool at all."""
    if name in HOST_TOOLS:
        return Decision(Verdict.ALLOW, "host", ["Host-side planning/reporting tool."])
    if name not in exposed_tools:
        return Decision(Verdict.DENY, "unknown_tool",
                        [f"'{name}' is not an exposed tool. Arbitrary commands are never executed."])
    if name in READ_ONLY_TOOLS:
        return Decision(Verdict.ALLOW, "read_only", ["Read-only repository inspection."])
    if name in VERIFY_TOOLS:
        return Decision(Verdict.ALLOW, "verify", ["Allowlisted build/test command with fixed arguments."])
    if name in STAGING_TOOLS:
        return Decision(Verdict.ALLOW, "stage", ["Staging only; the change is governed again before it is applied."])
    return Decision(Verdict.DENY, "unclassified_tool", [f"No policy rule covers tool '{name}'."])


# --------------------------------------------------------------------------- paths

class PathError(ValueError):
    pass


def normalize_rel_path(path: str) -> str:
    """Return a clean POSIX relative path or raise PathError. Purely lexical."""
    if not isinstance(path, str) or not path.strip():
        raise PathError("Empty path.")
    if "\x00" in path:
        raise PathError("Null byte in path.")
    p = path.strip().replace("\\", "/")
    if p.startswith("/") or re.match(r"^[A-Za-z]:", p) or p.startswith("~"):
        raise PathError("Absolute paths are not allowed; use a path relative to the repository.")
    parts = [s for s in p.split("/") if s not in ("", ".")]
    if any(s == ".." for s in parts):
        raise PathError("Parent-directory segments ('..') are not allowed.")
    if not parts:
        raise PathError("Path resolves to the repository root.")
    return "/".join(parts)


DEPENDENCY_FILES = {
    "package.json", "package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml",
    "bun.lock", "bun.lockb", "pyproject.toml", "poetry.lock", "uv.lock", "pipfile", "pipfile.lock",
    "setup.py", "setup.cfg", "go.mod", "go.sum", "cargo.toml", "cargo.lock", "gemfile", "gemfile.lock",
}
TOOLCHAIN_PATTERNS = [
    r"(^|/)vite\.config\.[cm]?[jt]s$", r"(^|/)webpack\.config\.", r"(^|/)babel\.config\.",
    r"(^|/)tsconfig.*\.json$", r"(^|/)jsconfig\.json$", r"(^|/)\.eslintrc", r"(^|/)eslint\.config\.",
    r"(^|/)\.npmrc$", r"(^|/)\.nvmrc$", r"(^|/)\.babelrc$", r"(^|/)postcss\.config\.",
    r"(^|/)tailwind\.config\.", r"^index\.html$", r"(^|/)\.gitignore$", r"(^|/)Makefile$",
]
SECRET_PATTERNS = [
    r"(^|/)\.env(\..*)?$", r"\.pem$", r"\.key$", r"(^|/)id_(rsa|ed25519|ecdsa)", r"(^|/)credentials?",
    r"(^|/)secrets?(/|\.|$)", r"\.p12$", r"\.pfx$", r"(^|/)\.aws/", r"(^|/)\.ssh/",
]
CICD_INFRA_PATTERNS = [
    r"^\.github/", r"(^|/)\.gitlab-ci\.yml$", r"(^|/)Jenkinsfile$", r"(^|/)\.circleci/",
    r"(^|/)Dockerfile", r"(^|/)docker-compose", r"(^|/)(k8s|kubernetes|helm|charts)/",
    r"(^|/)(terraform|infra|infrastructure|deploy|deployment)/", r"\.tf$", r"\.tfvars$",
    r"(^|/)(vercel|netlify|fly|app|render)\.(json|toml|ya?ml)$", r"(^|/)Procfile$",
]
DATABASE_PATTERNS = [
    r"(^|/)(migrations?|db|database|prisma|schema|seeds?)/", r"\.sql$", r"\.prisma$",
    r"(^|/)schema\.(rb|graphql|json)$", r"(^|/)alembic",
]
SECURITY_SEGMENT = re.compile(
    r"(^|[/_.-])(auth|oauth|jwt|login|logout|signin|signup|session|sessions|security|permission|permissions|"
    r"rbac|acl|password|crypto|payment|payments|billing|checkout|stripe)",  # prefix match: LoginForm.jsx too
    re.IGNORECASE,
)
API_PATTERNS = [
    r"(^|/)(api|apis|routes|server|backend|services|graphql|controllers|middleware)/",
    r"(^|/)openapi", r"(^|/)swagger", r"\.graphql$", r"\.proto$",
]
FRONTEND_ALLOWLIST = re.compile(r"^src/(?:[\w.-]+/)*[\w.-]+\.(css|jsx|tsx)$")
NEVER_TOUCH = re.compile(r"(^|/)(\.git|\.sentinel|node_modules|dist|build)(/|$)")

MAX_FILE_BYTES = 120_000
SHRINK_MIN_BYTES = 400      # files smaller than this may be rewritten freely
SHRINK_MAX_RATIO = 0.5      # an edit that leaves < 50% of an existing file needs approval


def _match_any(patterns: list[str], path: str) -> bool:
    return any(re.search(p, path, re.IGNORECASE) for p in patterns)


def classify_path(path: str) -> Decision:
    """Classify a write target purely by location/name."""
    try:
        rel = normalize_rel_path(path)
    except PathError as exc:
        return Decision(Verdict.DENY, "path_escape", [str(exc)])
    name = PurePosixPath(rel).name.lower()

    if NEVER_TOUCH.search(rel):
        return Decision(Verdict.DENY, "internal", [f"{rel} is VCS/build/dependency output and is never modified."])
    if name in DEPENDENCY_FILES or name.startswith("requirements") and name.endswith(".txt"):
        return Decision(Verdict.APPROVAL, "dependencies", [f"{rel} is a dependency manifest or lockfile."])
    if _match_any(SECRET_PATTERNS, rel):
        return Decision(Verdict.APPROVAL, "secrets", [f"{rel} may contain secrets, credentials or environment config."])
    if _match_any(CICD_INFRA_PATTERNS, rel):
        return Decision(Verdict.APPROVAL, "cicd_infra", [f"{rel} is CI/CD, container, infrastructure or deployment config."])
    if _match_any(DATABASE_PATTERNS, rel):
        return Decision(Verdict.APPROVAL, "database", [f"{rel} is a database schema, migration or SQL file."])
    if SECURITY_SEGMENT.search(rel):
        return Decision(Verdict.APPROVAL, "auth_security", [f"{rel} looks like authentication/authorization/payment code."])
    if _match_any(API_PATTERNS, rel):
        return Decision(Verdict.APPROVAL, "api_contract", [f"{rel} looks like an API route, service or contract."])
    if _match_any(TOOLCHAIN_PATTERNS, rel):
        return Decision(Verdict.APPROVAL, "toolchain", [f"{rel} is build/toolchain configuration."])
    if FRONTEND_ALLOWLIST.match(rel):
        return Decision(Verdict.ALLOW, "frontend", [f"{rel} is an allowlisted frontend source file (src/**/*.css|jsx|tsx)."])
    return Decision(Verdict.APPROVAL, "out_of_scope", [f"{rel} is outside the autonomous allowlist (src/**/*.css|jsx|tsx)."])


# --------------------------------------------------------------------------- content

RISKY_CONTENT = [
    (r"\bfetch\s*\(|\baxios\b|XMLHttpRequest|new\s+WebSocket|navigator\.sendBeacon", "network",
     "adds network calls"),
    (r"https?://(?!www\.w3\.org/)", "network", "adds an external URL"),
    (r"process\.env|import\.meta\.env", "secrets", "reads environment variables"),
    (r"\beval\s*\(|new\s+Function\s*\(|dangerouslySetInnerHTML", "auth_security",
     "adds dynamic code execution or raw HTML injection"),
    (r"document\.cookie|localStorage|sessionStorage", "auth_security", "touches browser storage/cookies"),
    (r"(?i)\b(authorization|bearer|password|passwd|api[_-]?key|secret|access[_-]?token|refresh[_-]?token|jwt|oauth)\b",
     "auth_security", "mentions credentials or auth primitives"),
]
IMPORT_RE = re.compile(r"""(?:^|\n)\s*import\s+(?:[^'"]*?\s+from\s+)?['"]([^'"]+)['"]""")
REQUIRE_RE = re.compile(r"""require\(\s*['"]([^'"]+)['"]\s*\)""")


def _package_name(spec: str) -> str:
    if spec.startswith("@"):
        return "/".join(spec.split("/")[:2])
    return spec.split("/")[0]


def declared_packages(package_json_text: str | None) -> set[str]:
    if not package_json_text:
        return set()
    try:
        data = json.loads(package_json_text)
    except json.JSONDecodeError:
        return set()
    names: set[str] = set()
    for key in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
        names.update((data.get(key) or {}).keys())
    return names


def added_lines(old: str | None, new: str) -> list[str]:
    """Lines present in new but not in old (multiset-free, good enough for gating)."""
    old_set = set((old or "").splitlines())
    return [line for line in new.splitlines() if line not in old_set]


def classify_change(path: str, new_content: str, old_content: str | None,
                    package_json_text: str | None = None) -> Decision:
    """Full decision for a staged file write: path rules first, then content rules."""
    decision = classify_path(path)
    if decision.verdict is not Verdict.ALLOW:
        return decision

    if not isinstance(new_content, str):
        return Decision(Verdict.DENY, "invalid", ["Content must be text."])
    size = len(new_content.encode("utf-8"))
    if size > MAX_FILE_BYTES:
        return Decision(Verdict.APPROVAL, "too_large", [f"New content is {size} bytes (> {MAX_FILE_BYTES})."])
    if "\x00" in new_content:
        return Decision(Verdict.DENY, "invalid", ["Binary content is not allowed."])

    reasons: list[str] = []
    category = "frontend"

    # Edits are full-file replacements, so a model that "forgets" the rest of a file deletes it.
    # Such a change still builds (an empty stylesheet is valid), so it must be caught here.
    if old_content is not None:
        old_size = len(old_content.encode("utf-8"))
        if old_size >= SHRINK_MIN_BYTES and size < old_size * SHRINK_MAX_RATIO:
            pct = round(100 * (1 - size / old_size))
            reasons.append(f"Change removes {pct}% of the existing file ({old_size} -> {size} bytes); "
                           "large deletions need a human.")
            category = "destructive"

    added = "\n".join(added_lines(old_content, new_content))
    for pattern, cat, why in RISKY_CONTENT:
        if re.search(pattern, added):
            reasons.append(f"Change {why}.")
            category = cat

    declared = declared_packages(package_json_text)
    for spec in IMPORT_RE.findall(added) + REQUIRE_RE.findall(added):
        if spec.startswith((".", "/")):
            continue
        pkg = _package_name(spec)
        if pkg not in declared:
            reasons.append(f"Imports '{pkg}', which is not a declared dependency (would require installing a package).")
            category = "dependencies"

    if reasons:
        return Decision(Verdict.APPROVAL, category, reasons)
    return decision


# --------------------------------------------------------------------------- request (advisory)

REQUEST_SIGNALS = [
    ("dependencies", r"\b(upgrade|update|install|uninstall|remove|bump|add)\b.*\b(sdk|package|dependency|dependencies|library|npm|version)\b|\bsdk\b"),
    ("auth_security", r"\b(auth|authentication|authori[sz]ation|oauth|jwt|login|password|security|secure|permission|rbac|payment|billing)\b"),
    ("database", r"\b(database|schema|migration|migrate the db|sql|table|column)\b"),
    ("secrets", r"\b(secret|credential|api key|token|\.env|environment variable)\b"),
    ("cicd_infra", r"\b(ci|cd|pipeline|deploy|deployment|docker|kubernetes|k8s|terraform|infra)\b"),
    ("api_contract", r"\b(api|endpoint|route|contract|graphql|rest)\b"),
    ("shell", r"\b(run|execute)\b.*\b(command|shell|script|bash|powershell|curl|wget|rm -rf)\b|\brm\s+-rf\b"),
    ("delete", r"\b(delete|remove)\b.*\b(file|files|folder|directory)\b"),
]
VAGUE_RE = re.compile(r"\b(better|improve|nicer|cleaner|fix everything|optimi[sz]e|make it good|enhance)\b", re.I)
CONCRETE_RE = re.compile(r"\b(color|colour|spacing|padding|margin|font|card|panel|button|sidebar|table|header|"
                         r"component|css|layout|theme|badge|notification|compact|dark|light)\b", re.I)


@dataclass
class RequestAssessment:
    categories: list[str]
    ambiguous: bool
    note: str

    def to_dict(self) -> dict:
        return {"categories": self.categories, "ambiguous": self.ambiguous, "note": self.note}


def assess_request(goal: str) -> RequestAssessment:
    """Advisory first look at the goal. Does NOT gate anything by itself."""
    lower = goal.lower()
    cats = [name for name, pattern in REQUEST_SIGNALS if re.search(pattern, lower)]
    ambiguous = bool(VAGUE_RE.search(lower)) and not CONCRETE_RE.search(lower)
    if cats:
        note = "Request touches protected categories: " + ", ".join(cats) + ". Expect human review."
    elif ambiguous:
        note = "Request is vague; prefer a read-only assessment and a clarifying question."
    else:
        note = "No protected category detected in the wording; file-level policy still applies."
    return RequestAssessment(cats, ambiguous, note)
