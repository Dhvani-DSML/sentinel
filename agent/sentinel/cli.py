"""SENTINEL command-line interface (Typer + Rich)."""
from __future__ import annotations

import asyncio
import os
import shutil
import sys
from pathlib import Path

import typer
from dotenv import load_dotenv
from rich.console import Console
from rich.panel import Panel
from rich.prompt import Prompt
from rich.syntax import Syntax
from rich.table import Table

from .agent import ApprovalRequest, RunOptions, Sentinel, deny_all_approver, stdin_is_interactive
from .llm import ModelError, gemini_from_env

app = typer.Typer(help="SENTINEL - autonomous software engineering agent (Gemini + MCP)", no_args_is_help=True)
console = Console()
AGENT_DIR = Path(__file__).resolve().parents[1]


def _load_env() -> None:
    load_dotenv(AGENT_DIR / ".env")
    load_dotenv()  # also honour a .env in the current directory


# ---------------------------------------------------------------- UI

def ui(kind: str, data: dict) -> None:
    if kind == "assessment":
        style = "yellow" if data["categories"] or data["ambiguous"] else "cyan"
        console.print(Panel(data["note"], title="Advisory pre-assessment (not authoritative)", border_style=style))
    elif kind == "git":
        console.print(f"[dim]git:[/] working on branch [bold]{data['branch']}[/] "
                      f"(checkpoint {data['checkpoint'][:10]}, from {data['original_branch']})")
    elif kind == "mcp":
        console.print(f"[dim]mcp:[/] connected over stdio, {len(data['tools'])} tools: {', '.join(data['tools'])}")
    elif kind == "thought" and data["text"].strip():
        console.print(Panel(data["text"].strip()[:1500], title="Agent", border_style="blue"))
    elif kind == "tool":
        args = ", ".join(f"{k}={_short(v)}" for k, v in data["args"].items() if k != "content")
        color = {"allow": "green", "deny": "red"}.get(data["verdict"], "yellow")
        console.print(f"  [{color}]\\[tool] {data['name']}[/]({args})  [dim]{data['verdict']}[/]")
    elif kind == "plan":
        t = Table(title=f"Plan · model risk estimate: {data['risk_assessment']} (advisory)", show_lines=False)
        t.add_column("#"), t.add_column("Action"), t.add_column("Files")
        for i, s in enumerate(data["steps"], 1):
            t.add_row(str(i), s["action"], ", ".join(s.get("files", [])))
        console.print(t)
    elif kind == "change":
        color = {"applied": "green", "denied": "red"}.get(data["status"], "yellow")
        console.print(f"[{color}]\\[change] {data['status'].upper()}[/] {data['path']}  [dim]{' '.join(data['reasons'])}[/]")
    elif kind == "verify":
        color = "green" if data["passed"] else "red"
        console.print(f"[{color}]verify:[/] build={data['build']} tests={data['tests']}")
    elif kind == "recovery":
        console.print(f"[yellow]recovery attempt {data['attempt']}/{data['max']}: returning build errors to the agent[/]")
    elif kind == "rollback":
        console.print(f"[red]rolled back:[/] {', '.join(data['files']) or '(nothing)'}")


def _short(v, n: int = 60) -> str:
    s = str(v).replace("\n", " ")
    return s if len(s) <= n else s[:n] + "..."


def interactive_approver(req: ApprovalRequest) -> str:
    body = [f"[bold]What:[/] {req.what}",
            "[bold]Why it is risky:[/]\n" + "\n".join(f"  • {w}" for w in req.why_risky),
            "[bold]Affected:[/] " + (", ".join(req.affected) or "-"),
            f"[bold]Impact / compatibility:[/] {req.impact or '-'}",
            "[bold]Proposed steps:[/]\n" + "\n".join(f"  {i}. {s}" for i, s in enumerate(req.steps, 1)),
            f"[bold]Rollback:[/] {req.rollback or '-'}"]
    console.print(Panel("\n".join(body), title=f"!! HUMAN APPROVAL REQUIRED - {req.title}", border_style="red"))
    if req.diff:
        console.print(Syntax(req.diff, "diff", theme="ansi_dark", word_wrap=True))
    if req.kind == "review_plan":
        console.print("[dim]Approving a review plan records your decision; SENTINEL will not execute "
                      "protected migrations/upgrades itself.[/]")
    return Prompt.ask("Decision", choices=["approve", "reject", "defer"], default="defer")


OUTCOME_COLORS = {"completed": "green", "partially_completed": "yellow", "blocked_for_review": "yellow",
                  "needs_clarification": "cyan", "no_change": "white"}


def _print_report(report, show_diff: bool = True, review_hint: bool = True) -> None:
    if report.diff and show_diff:
        console.print(Panel(Syntax(report.diff[:12000], "diff", theme="ansi_dark", word_wrap=True),
                            title="Git diff (vs checkpoint)"))
    color = OUTCOME_COLORS.get(report.outcome, "red")
    t = Table(show_header=False, box=None)
    for k, v in [("Outcome", f"[{color}]{report.outcome}[/]"), ("Summary", report.summary),
                 ("Branch", report.git.get("branch", "-")), ("Commit", report.commit or "-"),
                 ("Tool calls", f"{report.tool_calls} ({report.mcp_calls} over MCP, {report.denied_tool_calls} denied)"),
                 ("Verification", ", ".join(f"build={v['build']}/tests={v['tests']}" for v in report.verification) or "not run"),
                 ("Recovery attempts", str(report.recovery_attempts)), ("Duration", f"{report.duration_s}s"),
                 ("Trace", report.trace_path)]:
        t.add_row(f"[bold]{k}[/]", str(v))
    console.print(Panel(t, title="Result", border_style=color))
    if review_hint and report.outcome in ("completed", "partially_completed") and report.git.get("original_branch"):
        console.print(f"[dim]Review: git diff {report.git['original_branch']}..{report.git['branch']}   "
                      f"Discard: git checkout {report.git['original_branch']} && git branch -D {report.git['branch']}[/]")


# ---------------------------------------------------------------- commands

@app.command()
def run(
    goal: str = typer.Argument(..., help="What you want done, in plain language."),
    repo: Path = typer.Option(Path("../website"), "--repo", "-r", help="Repository to work on."),
    init_git: bool = typer.Option(False, "--init-git", help="Initialise Git with a baseline commit if needed."),
    non_interactive: bool = typer.Option(False, "--non-interactive",
                                         help="Never prompt; every approval request is deferred."),
    model: str = typer.Option(None, "--model", help="Override GEMINI_MODEL."),
    max_steps: int = typer.Option(30, help="Maximum model turns per phase."),
    max_recovery: int = typer.Option(2, help="Maximum self-correction attempts after a failed build."),
    no_commit: bool = typer.Option(False, "--no-commit", help="Leave verified changes uncommitted on the branch."),
    runs_dir: Path = typer.Option(AGENT_DIR / "runs", help="Where traces and reports are written."),
):
    """Run SENTINEL against a local repository."""
    _load_env()
    repo = repo.resolve()
    if not repo.is_dir():
        console.print(f"[red]Repository not found: {repo}[/]")
        raise typer.Exit(2)
    try:
        backend = gemini_from_env(model)
    except ModelError as exc:
        console.print(f"[red]{exc}[/]")
        raise typer.Exit(2)

    approver = interactive_approver if (stdin_is_interactive() and not non_interactive) else deny_all_approver
    opts = RunOptions(max_steps=max_steps, max_recovery_attempts=max_recovery, init_git=init_git,
                      commit=not no_commit, runs_dir=runs_dir)
    console.print(Panel(goal, title=f"SENTINEL · {backend.name}", border_style="cyan"))
    report = asyncio.run(Sentinel(backend, approver, opts, ui).run(goal, repo))

    _print_report(report)
    raise typer.Exit(0 if report.outcome not in ("error", "failed", "aborted") else 1)


CHAT_HELP = """[bold]Type what you want changed[/] in plain language, e.g. "make the sidebar darker".
Each message is one full SENTINEL run: safe edits are applied, risky ones ask you first,
the build is verified, and the result is committed on this session's branch.
Follow-ups can refer to earlier messages ("now make it smaller").
If SENTINEL asks a question, just type your answer.

Commands:
  [bold]/diff[/]      all changes in this session
  [bold]/status[/]    branch, commits, last result
  [bold]/undo[/]      drop SENTINEL's last commit
  [bold]/tools[/]     list the MCP tools
  [bold]/tool[/]      call one MCP tool yourself, e.g.
              /tool read_file path=src/App.jsx
  [bold]/help[/]      show this text
  [bold]/exit[/]      leave (work stays on the branch)
  [bold]Ctrl+C[/]     cancel the current run"""


@app.command()
def chat(
    repo: Path = typer.Option(Path("../website"), "--repo", "-r", help="Repository to work on."),
    init_git: bool = typer.Option(False, "--init-git", help="Initialise Git with a baseline commit if needed."),
    non_interactive: bool = typer.Option(False, "--non-interactive",
                                         help="Never prompt for approval; every approval request is deferred."),
    model: str = typer.Option(None, "--model", help="Override GEMINI_MODEL."),
    max_steps: int = typer.Option(30, help="Maximum model turns per phase."),
    max_recovery: int = typer.Option(2, help="Maximum self-correction attempts after a failed build."),
    runs_dir: Path = typer.Option(AGENT_DIR / "runs", help="Where traces and reports are written."),
):
    """Talk to SENTINEL: give it one request after another on a single session branch."""
    from .chat import ChatSession

    _load_env()
    repo = repo.resolve()
    if not repo.is_dir():
        console.print(f"[red]Repository not found: {repo}[/]")
        raise typer.Exit(2)
    try:
        backend = gemini_from_env(model)
    except ModelError as exc:
        console.print(f"[red]{exc}[/]")
        raise typer.Exit(2)

    interactive = stdin_is_interactive() and not non_interactive
    approver = interactive_approver if interactive else deny_all_approver
    opts = RunOptions(max_steps=max_steps, max_recovery_attempts=max_recovery, init_git=init_git,
                      commit=True, runs_dir=runs_dir)
    session = ChatSession(repo, backend, approver, opts, ui)
    from .changes import git as _git
    start = _git(repo, "rev-parse", "--abbrev-ref", "HEAD", check=False).strip() if (repo / ".git").exists() else "-"
    console.print(Panel(f"Repository: {repo}\nModel: {backend.name}\nStarting from branch: {start}\n"
                        f"Session branch: {session.branch}\n\n" + CHAT_HELP,
                        title="SENTINEL chat", border_style="cyan"))
    if start.startswith("sentinel/"):
        console.print(f"[yellow]Note: you are on {start}, an earlier SENTINEL branch, so this session builds on "
                      f"its changes. To start fresh, /exit and run: git -C {repo} checkout master[/]")
    if not interactive:
        console.print("[yellow]Approvals are off (non-interactive): risky changes will be deferred, not applied.[/]")

    while True:
        try:
            label = "[bold cyan]answer[/]" if session.pending_question else "[bold cyan]you[/]"
            message = console.input(f"\n{label} > ").strip()
        except (EOFError, KeyboardInterrupt):
            console.print()
            break
        if not message:
            continue
        cmd = message.lower()
        if cmd in ("/exit", "/quit", "exit", "quit"):
            break
        if cmd == "/help":
            console.print(CHAT_HELP)
            continue
        if cmd == "/diff":
            d = session.diff()
            console.print(Syntax(d[:20000], "diff", theme="ansi_dark", word_wrap=True) if d
                          else "[dim]No changes in this session yet.[/]")
            continue
        if cmd == "/status":
            last = session.turns[-1] if session.turns else None
            console.print(f"Branch: [bold]{session.current_branch()}[/] (session: {session.branch})\n"
                          f"Requests: {len(session.turns)}   Commits: {len(session.commits)}\n"
                          f"Last result: {last.outcome + ' - ' + last.summary[:200] if last else '-'}\n"
                          + (session.diff_stat() or ""))
            continue
        if cmd == "/undo":
            console.print(session.undo())
            continue
        if cmd == "/tools" or cmd == "/tool" or cmd.startswith("/tool "):
            _chat_tool(repo, message)
            continue
        if cmd.startswith("/"):
            console.print(f"[red]Unknown command {message}[/]. Type /help.")
            continue

        try:
            report = asyncio.run(session.send(message))
        except KeyboardInterrupt:
            session.discard_uncommitted()
            console.print("[yellow]Run cancelled; uncommitted changes from it were discarded.[/]")
            continue
        _print_report(report, show_diff=False, review_hint=False)
        if report.outcome == "needs_clarification":
            console.print(Panel(report.summary, title="SENTINEL needs more detail - reply below",
                                border_style="cyan"))
        elif report.outcome == "aborted":
            console.print("[yellow]Fix the problem above (or /exit), then send your request again.[/]")

    console.print(Panel(_chat_goodbye(session), title="Session ended", border_style="cyan"))


def _chat_tool(repo: Path, message: str) -> None:
    """Make one MCP tool call by hand from the chat prompt (no model involved)."""
    import json
    import tempfile

    from .chat import parse_tool_command
    from .mcp_client import connect

    name, args = parse_tool_command(message)

    async def go():
        with tempfile.TemporaryDirectory() as staging:   # proposals are staged here, never applied
            async with connect(repo, Path(staging)) as ws:
                if not name:
                    for t in ws.tools.values():
                        props = t.input_schema.get("properties", {})
                        req = set(t.input_schema.get("required", []))
                        sig = ", ".join(f"{p}{'' if p in req else '?'}" for p in props)
                        console.print(f"  [bold]{t.name}[/]({sig})  [dim]{t.description.splitlines()[0][:80]}[/]")
                    console.print("[dim]? = optional. Call one with: /tool read_file path=src/App.jsx[/]")
                    return
                if name not in ws.tools:
                    console.print(f"[red]No MCP tool named {name}.[/] Type /tools to list them.")
                    return
                console.print(f"[dim]>>> tools/call {json.dumps({'name': name, 'arguments': args})}[/]")
                result = await ws.call(name, args)
                text = json.dumps(result, indent=2, ensure_ascii=False)
                color = "green" if result.get("ok", True) else "red"
                console.print(Panel(text[:6000] + ("\n...(truncated)" if len(text) > 6000 else ""),
                                    title=f"<<< {name}", border_style=color))
                if name == "propose_file_change" and result.get("ok"):
                    console.print("[dim]Staged in a temporary folder only; the repository was not modified.[/]")

    try:
        asyncio.run(go())
    except KeyboardInterrupt:
        console.print("[yellow]Tool call cancelled.[/]")
    except Exception as exc:
        console.print(f"[red]Tool call failed: {type(exc).__name__}: {exc}[/]")


def _chat_goodbye(session) -> str:
    if not session.commits:
        return "No changes were committed in this session."
    base = session.start_branch or "master"
    return (f"{len(session.commits)} commit(s) on [bold]{session.branch}[/]\n{session.diff_stat()}\n\n"
            f"Keep:    git checkout {base} && git merge {session.branch}\n"
            f"Discard: git checkout {base} && git branch -D {session.branch}")


@app.command()
def models():
    """List Gemini models available to your API key that support generateContent."""
    _load_env()
    key = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
    if not key:
        console.print("[red]GEMINI_API_KEY is not set.[/]")
        raise typer.Exit(2)
    from google import genai
    client = genai.Client(api_key=key)
    t = Table("model", "display name")
    for m in client.models.list():
        actions = getattr(m, "supported_actions", None) or []
        if not actions or "generateContent" in actions:
            t.add_row((m.name or "").removeprefix("models/"), getattr(m, "display_name", "") or "")
    console.print(t)
    console.print(f"Configured GEMINI_MODEL: [bold]{os.getenv('GEMINI_MODEL') or '(unset)'}[/]")


@app.command()
def doctor(repo: Path = typer.Option(Path("../website"), "--repo", "-r")):
    """Check the local environment without calling the model."""
    _load_env()
    checks = [
        ("python >= 3.11", sys.version_info >= (3, 11), sys.version.split()[0]),
        ("git on PATH", shutil.which("git") is not None, shutil.which("git") or "missing"),
        ("npm on PATH", shutil.which("npm") is not None, shutil.which("npm") or "missing"),
        ("GEMINI_API_KEY set", bool(os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")), "hidden"),
        ("GEMINI_MODEL set", bool(os.getenv("GEMINI_MODEL")), os.getenv("GEMINI_MODEL") or "unset"),
        ("repo exists", repo.resolve().is_dir(), str(repo.resolve())),
        ("repo is git", (repo / ".git").exists(), "use --init-git on first run" if not (repo / ".git").exists() else "yes"),
        ("node_modules installed", (repo / "node_modules").exists(), "run npm install in the repo"),
    ]
    t = Table("check", "ok", "detail")
    for name, good, detail in checks:
        t.add_row(name, "[green]yes[/]" if good else "[red]no[/]", detail)
    console.print(t)


if __name__ == "__main__":
    app()
