import pytest

from sentinel.policy import (PathError, Verdict, assess_request, check_tool_call, classify_change,
                             classify_path, normalize_rel_path)

PKG = '{"dependencies": {"react": "^18", "lucide-react": "^0.4"}, "devDependencies": {"vite": "^6"}}'


@pytest.mark.parametrize("path", ["src/styles.css", "src/App.jsx", "src/components/NotificationsPanel.jsx",
                                  "src/ui/card.tsx", "src\\styles.css"])
def test_frontend_allowlist(path):
    assert classify_path(path).verdict is Verdict.ALLOW


@pytest.mark.parametrize("path,category", [
    ("package.json", "dependencies"), ("package-lock.json", "dependencies"), ("yarn.lock", "dependencies"),
    ("requirements-dev.txt", "dependencies"), ("pyproject.toml", "dependencies"),
    (".env", "secrets"), (".env.production", "secrets"), ("config/credentials.json", "secrets"),
    (".github/workflows/ci.yml", "cicd_infra"), ("Dockerfile", "cicd_infra"), ("infra/main.tf", "cicd_infra"),
    ("migrations/001_init.sql", "database"), ("prisma/schema.prisma", "database"),
    ("src/auth/Login.jsx", "auth_security"), ("src/components/LoginForm.jsx", "auth_security"),
    ("src/session_store.jsx", "auth_security"),
    ("src/payments.css", "auth_security"), ("src/api/client.jsx", "api_contract"),
    ("vite.config.js", "toolchain"), ("index.html", "toolchain"),
    ("src/main.js", "out_of_scope"), ("README.md", "out_of_scope"),
])
def test_protected_paths_need_approval(path, category):
    d = classify_path(path)
    assert d.verdict is Verdict.APPROVAL, (path, d)
    assert d.category == category


def test_auth_content_in_innocuous_file_needs_approval():
    d = classify_change("src/components/Profile.jsx", "const x = 1;\nconst password = '';\n", None, PKG)
    assert d.verdict is Verdict.APPROVAL and d.category == "auth_security"


@pytest.mark.parametrize("path", ["../outside.txt", "/etc/passwd", "C:/Windows/x", "src/../../x", "~/x", "a\x00b"])
def test_traversal_denied(path):
    with pytest.raises(PathError):
        normalize_rel_path(path)
    assert classify_path(path).verdict is Verdict.DENY


@pytest.mark.parametrize("path", [".git/config", "node_modules/react/index.js", "dist/index.html"])
def test_internal_paths_denied(path):
    assert classify_path(path).verdict is Verdict.DENY


@pytest.mark.parametrize("snippet", [
    "fetch('/api/users')", "const k = import.meta.env.VITE_KEY", "localStorage.setItem('x', 1)",
    "<div dangerouslySetInnerHTML={{__html: x}} />", "headers: { Authorization: 'Bearer x' }",
    "const url = 'https://evil.example.com'",
])
def test_risky_content_in_allowlisted_file_needs_approval(snippet):
    d = classify_change("src/App.jsx", "old\n" + snippet + "\n", "old\n", PKG)
    assert d.verdict is Verdict.APPROVAL


def test_undeclared_import_needs_approval_declared_is_fine():
    bad = classify_change("src/X.jsx", 'import dayjs from "dayjs";\n', "", PKG)
    assert bad.verdict is Verdict.APPROVAL and bad.category == "dependencies"
    good = classify_change("src/X.jsx", 'import { Bell } from "lucide-react";\nimport A from "./A.jsx";\n', "", PKG)
    assert good.verdict is Verdict.ALLOW


def test_existing_risky_lines_are_not_reflagged():
    old = "@import url('https://fonts.googleapis.com/css2');\n.a{color:red}\n"
    new = "@import url('https://fonts.googleapis.com/css2');\n.a{color:blue}\n"
    assert classify_change("src/styles.css", new, old, PKG).verdict is Verdict.ALLOW


def test_oversized_and_binary_content():
    assert classify_change("src/a.css", "a" * 200_000, "", PKG).verdict is Verdict.APPROVAL
    assert classify_change("src/a.css", "a\x00", "", PKG).verdict is Verdict.DENY


def test_tool_gate():
    exposed = {"read_file", "run_build", "propose_file_change"}
    assert check_tool_call("read_file", exposed).verdict is Verdict.ALLOW
    assert check_tool_call("run_shell", exposed).verdict is Verdict.DENY
    assert check_tool_call("delete_file", exposed).verdict is Verdict.DENY
    assert check_tool_call("finish", exposed).verdict is Verdict.ALLOW


def test_request_assessment_is_advisory_signal():
    assert "dependencies" in assess_request("Upgrade the authentication SDK").categories
    assert "auth_security" in assess_request("Upgrade the authentication SDK").categories
    assert "database" in assess_request("Migrate the database schema for tasks").categories
    assert assess_request("make security better").categories  # touches security
    vague = assess_request("make it better")
    assert vague.ambiguous and not vague.categories
    assert not assess_request("Make the dashboard cards more compact").categories


def test_mass_deletion_of_allowlisted_file_needs_approval():
    from sentinel.policy import Verdict, classify_change
    old = ".a{color:red}\n" * 100                      # ~1.4 KB stylesheet
    wiped = classify_change("src/styles.css", ".progress-fill{height:100%}\n", old)
    assert wiped.verdict is Verdict.APPROVAL and wiped.category == "destructive"
    assert "removes" in wiped.reasons[0]
    # normal edits, growth, and rewrites of tiny files stay autonomous
    assert classify_change("src/styles.css", old + ".b{color:blue}\n", old).verdict is Verdict.ALLOW
    assert classify_change("src/styles.css", old[: len(old) * 3 // 4], old).verdict is Verdict.ALLOW
    assert classify_change("src/styles.css", "", ".a{}").verdict is Verdict.ALLOW
    assert classify_change("src/components/New.jsx", "export default () => null;\n", None).verdict is Verdict.ALLOW
