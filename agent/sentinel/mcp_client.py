"""Host-side MCP client: spawns the workspace server over stdio and calls tools."""
from __future__ import annotations

import json
import os
import sys
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


@dataclass
class McpTool:
    name: str
    description: str
    input_schema: dict


class WorkspaceMcp:
    """Thin wrapper over a live ClientSession. Every call crosses the stdio boundary."""

    def __init__(self, session: ClientSession, tools: list[McpTool], server_pid_hint: str):
        self.session = session
        self.tools = {t.name: t for t in tools}
        self.server_pid_hint = server_pid_hint
        self.calls = 0

    async def call(self, name: str, arguments: dict[str, Any] | None = None) -> dict:
        self.calls += 1
        result = await self.session.call_tool(name, arguments or {})
        return parse_tool_result(result)


def parse_tool_result(result: Any) -> dict:
    """Normalise a CallToolResult into a plain dict."""
    structured = getattr(result, "structured_content", None) or getattr(result, "structuredContent", None)
    is_error = bool(getattr(result, "is_error", False) or getattr(result, "isError", False))
    if isinstance(structured, dict):
        data = structured.get("result", structured) if set(structured) == {"result"} else structured
        if isinstance(data, dict):
            if is_error:
                data.setdefault("ok", False)
            return data
    texts = [getattr(c, "text", "") for c in (getattr(result, "content", None) or []) if getattr(c, "text", None)]
    joined = "\n".join(texts)
    try:
        data = json.loads(joined)
        if isinstance(data, dict):
            return data
    except json.JSONDecodeError:
        pass
    if is_error:
        return {"ok": False, "error": {"code": "tool_error", "message": joined[:2000]}}
    return {"ok": True, "text": joined}


def server_params(repo: Path, staging: Path) -> StdioServerParameters:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GEMINI_", "GOOGLE_API"))}
    env.update({"SENTINEL_WORKSPACE": str(repo.resolve()), "SENTINEL_STAGING": str(staging.resolve()),
                "PYTHONIOENCODING": "utf-8"})
    return StdioServerParameters(
        command=sys.executable,                     # the same interpreter/venv as the host
        args=["-m", "sentinel.workspace_server"],
        env=env,                                    # API keys are deliberately not forwarded
        cwd=str(repo.resolve()),
    )


@asynccontextmanager
async def connect(repo: Path, staging: Path, errlog=None) -> AsyncIterator[WorkspaceMcp]:
    params = server_params(repo, staging)
    kwargs = {"errlog": errlog} if errlog is not None else {}
    async with stdio_client(params, **kwargs) as (read, write):
        async with ClientSession(read, write) as session:
            init = await session.initialize()
            listed = await session.list_tools()
            tools = [McpTool(t.name, t.description or "", dict(getattr(t, "input_schema", None)
                                                                  or getattr(t, "inputSchema", {}) or {}))
                     for t in listed.tools]
            info = getattr(init, "server_info", None) or getattr(init, "serverInfo", None)
            yield WorkspaceMcp(session, tools, getattr(info, "name", "unknown"))
