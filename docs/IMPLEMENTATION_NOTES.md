# Implementation notes (scaffold → MVP)

Environment used: Python 3.13, Node 22, npm 10, Git 2.43, google-genai 3.6.1, mcp 2.3.0, Linux.
The Gemini API host was not reachable from the build sandbox, so no live model calls were made.

## Phase 1: validate scaffold

| Command | Result |
|---|---|
| `cd website && npm install && npm run build` | passed (vite 6.4, 1577 modules) |
| `pip install -e agent` | installed; resolved **mcp 2.3.0** and **google-genai 3.6.1** |
| `python -c "import sentinel.cli"` | imports, but the server and run path were broken (below) |

Defects found in the scaffold:

1. `from mcp.server.fastmcp import FastMCP` fails on mcp 2.x (renamed to `mcp.server.mcpserver.MCPServer`). `mcp>=1.2` pulled 2.x, so the server crashed at start-up.
2. `tools=[session]` relied on the SDK's experimental MCP auto-execution, which bypasses any host policy gate. It also made a single `generate_content` call and never looped.
3. Model env var mismatch: `.env.example` set `SENTINEL_MODEL`, the code defaulted to a hard-coded id, the handoff asked for `GEMINI_MODEL`.
4. `"\\n"` inside f-strings printed literal `\n`; `results.csv` was written with literal `\n` instead of newlines.
5. `replace("\\\\", "/")` never matched Windows separators.
6. Pending changes were written to `.sentinel_pending/` **inside** the repo, which dirtied Git status, and were applied whenever the path looked allowed, with no content check, staleness check, Git safety or rollback.
7. The server was launched with `"python"` (could be a different interpreter from the venv).
8. Nexus had no `.gitignore` (node_modules would be committed by `--init-git`).

## Phase 2: MCP vertical slice

- Server rewritten for mcp 2.x (falls back to 1.x import), launched as `sys.executable -m sentinel.workspace_server`
  with `SENTINEL_WORKSPACE`, `SENTINEL_STAGING` and `cwd` set; `GEMINI_*` vars are stripped from its env.
- Added `list_files`, `search_codebase`, `get_git_status`, `git_diff`, `run_tests`, `list_staged_changes`;
  structured `{"ok": false, "error": {code, message}}` errors; size and result caps.
- Staging moved outside the repo (server refuses staging inside the workspace).
- Proof: `tests/test_mcp_integration.py` (server PID ≠ host PID, tools listed over stdio, traversal + symlink escape rejected, build through MCP).

## Phase 3: Gemini orchestration

- Introspected google-genai 3.6.1: `FunctionDeclaration(parameters_json_schema=…)`, `AutomaticFunctionCallingConfig(disable=True)`,
  `FunctionResponse(id=…)`, `response.function_calls`, `errors.APIError.code`.
- Host loop: model turn → for each call: tool gate → (host tool | MCP call) → trace → function responses (ids preserved, one user turn) → repeat. Step budget, nudges if the model stops without `finish`, blocked-response handling, retry with backoff on 408/429/5xx.
- Structured contract: `submit_plan` (required before staging) and `finish`, validated with Pydantic.
- Proof: `tests/test_gemini_adapter.py` (real SDK types, HTTP faked).

## Phases 4–5: change lifecycle, verification, recovery

- `ChangeManager`: refuses dirty trees, branches to `sentinel/<run_id>`, recomputes policy at apply time, rejects stale proposals (hash of base content), per-path rollback to the checkpoint (deletes created files), commits only verified changes, cleans up empty branches.
- Approval: approve / reject / defer, non-interactive ⇒ defer; approved changes are revalidated before writing.
- Verify after applying: `run_build` + `run_tests` through MCP. On failure the output goes back to the model; at most `--max-recovery` (default 2) rounds; a round with no applicable fix or an exhausted budget triggers rollback and `failed`.
- Proof: `tests/test_agent_loop.py`.

## Phase 6: evaluation and packaging

- `sentinel-eval` harness with automated judging, labelled trace export, metrics JSON.
- **Not run live** (no API access from the build sandbox). `evaluation/results.csv` contains only the header.

## Final test run

```
cd agent && pytest
74 passed
```

## Ideas not implemented

Patch/diff-based edits; durable approval resume (LangGraph checkpointer or SQLite); visual regression check
(Playwright screenshot diff); per-run token/cost accounting in metrics; Windows CI run of the test suite.
