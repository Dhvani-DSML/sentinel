"""Call one SENTINEL MCP tool by hand - no Gemini, no API key.

Spawns the real workspace server (sentinel.workspace_server) as a separate process, talks to it
over stdio JSON-RPC exactly like the agent does, calls one tool and prints the request and result.

Usage (from agent/, venv active):
    python examples/mcp_call.py                                  # list the tools and their arguments
    python examples/mcp_call.py inspect_project
    python examples/mcp_call.py read_file path=src/App.jsx max_lines=15
    python examples/mcp_call.py search_codebase query=stat-card
    python examples/mcp_call.py propose_file_change path=src/styles.css content="body{}" reason=demo
    python examples/mcp_call.py read_file path=../../agent/.env  # blocked: outside the repo

Arguments are key=value; values that parse as JSON (numbers, true/false) are converted.
--repo PATH picks the repository (default ../website).
"""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sentinel.mcp_client import connect  # noqa: E402


def parse_args(argv: list[str]) -> tuple[Path, str | None, dict]:
    repo = Path(__file__).resolve().parents[2] / "website"
    tool, args, i = None, {}, 0
    while i < len(argv):
        a = argv[i]
        if a == "--repo":
            repo, i = Path(argv[i + 1]), i + 2
            continue
        if "=" in a:
            k, v = a.split("=", 1)
            try:
                args[k] = json.loads(v)
            except json.JSONDecodeError:
                args[k] = v
        elif tool is None:
            tool = a
        i += 1
    return repo.resolve(), tool, args


async def main() -> None:
    repo, tool, args = parse_args(sys.argv[1:])
    with tempfile.TemporaryDirectory() as staging:      # proposals land here, never in the repo
        async with connect(repo, Path(staging)) as ws:
            if tool is None:
                print(f"MCP server connected over stdio. Repo: {repo}\n")
                for t in ws.tools.values():
                    props = t.input_schema.get("properties", {})
                    req = set(t.input_schema.get("required", []))
                    sig = ", ".join(f"{p}{'' if p in req else '?'}" for p in props)
                    print(f"  {t.name}({sig})\n      {t.description.splitlines()[0][:100]}")
                print("\nOptional arguments are marked with ?. Example: "
                      "python examples/mcp_call.py read_file path=src/App.jsx max_lines=15")
                return
            if tool not in ws.tools:
                print(f"No such tool: {tool}. Available: {', '.join(sorted(ws.tools))}")
                return
            print(f">>> tools/call  {json.dumps({'name': tool, 'arguments': args})}")
            result = await ws.call(tool, args)
            text = json.dumps(result, indent=2, ensure_ascii=False)
            print(f"<<< result\n{text[:4000]}{' ...(truncated)' if len(text) > 4000 else ''}")
            if tool == "propose_file_change" and result.get("ok"):
                print(f"\nStaged only. The repo file was NOT modified; the proposal was written to a temp "
                      f"staging dir that is now deleted.")


if __name__ == "__main__":
    asyncio.run(main())
