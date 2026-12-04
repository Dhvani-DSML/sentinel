"""Model backends.

GeminiBackend uses the official google-genai SDK with *manual* function calling:
automatic function calling is disabled so that every tool call the model makes
is returned to SENTINEL's host loop, checked by the deterministic policy,
traced, and only then forwarded to the MCP server. (The SDK can also accept an
MCP ClientSession directly in `tools` and execute calls itself; we avoid that on
purpose because it would bypass the policy gate.)

ScriptedBackend replays a fixed sequence of turns. It is used by the test suite
to exercise the real host loop and the real MCP server without network access.
"""
from __future__ import annotations

import asyncio
import os
import random
import sys
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol


@dataclass
class ToolSpec:
    name: str
    description: str
    parameters: dict


@dataclass
class ToolCall:
    name: str
    args: dict
    id: str | None = None


@dataclass
class ModelTurn:
    text: str = ""
    calls: list[ToolCall] = field(default_factory=list)
    finish_reason: str | None = None
    usage: dict | None = None


class ModelError(RuntimeError):
    """Unrecoverable model/API failure (after bounded retries)."""

    def __init__(self, message: str, code: int | None = None):
        super().__init__(message)
        self.code = code


class ModelBackend(Protocol):
    name: str

    def start(self, system: str, user: str, tools: list[ToolSpec]) -> None: ...
    async def step(self) -> ModelTurn: ...
    def add_tool_results(self, results: list[tuple[ToolCall, dict]]) -> None: ...
    def add_user(self, text: str) -> None: ...


class GeminiBackend:
    RETRYABLE = {408, 429, 500, 502, 503, 504}
    # Overload-type failures that justify moving to a fallback model once retries are spent.
    FALLBACK_ON = {429, 500, 502, 503, 504}

    def __init__(self, model: str, api_key: str, max_retries: int = 4, temperature: float | None = None,
                 fallback_models: list[str] | None = None):
        from google import genai
        from google.genai import types

        self.types = types
        self.client = genai.Client(api_key=api_key)
        self.model = model
        self.name = f"gemini:{model}"
        self.fallback_models = [m for m in (fallback_models or []) if m and m != model]
        self.model_switches: list[dict[str, Any]] = []
        self.max_retries = max_retries
        self.temperature = temperature
        self.history: list[Any] = []
        self.config = None

    def start(self, system: str, user: str, tools: list[ToolSpec]) -> None:
        t = self.types
        decls = [t.FunctionDeclaration(name=s.name, description=s.description[:1000],
                                       parameters_json_schema=s.parameters) for s in tools]
        kwargs: dict[str, Any] = dict(
            system_instruction=system,
            tools=[t.Tool(function_declarations=decls)],
            automatic_function_calling=t.AutomaticFunctionCallingConfig(disable=True),
            tool_config=t.ToolConfig(function_calling_config=t.FunctionCallingConfig(
                mode=t.FunctionCallingConfigMode.AUTO)),
        )
        if self.temperature is not None:
            kwargs["temperature"] = self.temperature
        self.config = t.GenerateContentConfig(**kwargs)
        self.history = [t.Content(role="user", parts=[t.Part(text=user)])]

    async def step(self) -> ModelTurn:
        while True:
            try:
                resp = await self._generate()
                break
            except ModelError as exc:
                if exc.code in self.FALLBACK_ON and self.fallback_models:
                    nxt = self.fallback_models.pop(0)
                    self.model_switches.append({"from": self.model, "to": nxt, "reason": f"HTTP {exc.code}"})
                    print(f"[sentinel] {self.model} unavailable (HTTP {exc.code}); falling back to {nxt}",
                          file=sys.stderr, flush=True)
                    self.model = nxt
                    self.name = f"gemini:{nxt}"
                    continue
                raise

        usage = None
        if getattr(resp, "usage_metadata", None):
            u = resp.usage_metadata
            usage = {"prompt": getattr(u, "prompt_token_count", None),
                     "output": getattr(u, "candidates_token_count", None)}
        if not resp.candidates:
            block = getattr(getattr(resp, "prompt_feedback", None), "block_reason", None)
            return ModelTurn(finish_reason=f"blocked:{block}", usage=usage)
        cand = resp.candidates[0]
        content = cand.content
        if content is not None and content.parts:
            self.history.append(content)  # keep raw content so thought signatures survive
        text = "".join(p.text for p in (content.parts if content and content.parts else [])
                       if getattr(p, "text", None) and not getattr(p, "thought", False))
        calls = [ToolCall(name=fc.name, args=dict(fc.args or {}), id=getattr(fc, "id", None))
                 for fc in (resp.function_calls or [])]
        reason = getattr(cand, "finish_reason", None)
        return ModelTurn(text=text, calls=calls, finish_reason=str(reason) if reason else None, usage=usage)

    async def _generate(self):
        from google.genai import errors

        delay = 2.0
        for attempt in range(self.max_retries + 1):
            try:
                return await self.client.aio.models.generate_content(
                    model=self.model, contents=self.history, config=self.config)
            except errors.APIError as exc:
                code = getattr(exc, "code", None)
                if code in self.RETRYABLE and attempt < self.max_retries:
                    await asyncio.sleep(delay + random.random())
                    delay = min(delay * 2, 30)
                    continue
                raise ModelError(f"Gemini API error {code}: {getattr(exc, 'message', exc)}", code=code) from exc
            except Exception as exc:  # network errors etc.
                if attempt < self.max_retries:
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, 30)
                    continue
                raise ModelError(f"Gemini request failed: {exc}") from exc
        raise ModelError("Gemini request failed: retries exhausted")

    def add_tool_results(self, results: list[tuple[ToolCall, dict]]) -> None:
        t = self.types
        parts = [t.Part(function_response=t.FunctionResponse(id=call.id, name=call.name, response=result))
                 for call, result in results]
        self.history.append(t.Content(role="user", parts=parts))

    def add_user(self, text: str) -> None:
        t = self.types
        last = self.history[-1] if self.history else None
        if last is not None and last.role == "user":
            # Keep strict user/model alternation: append to the pending user turn
            # (e.g. after function responses) instead of opening a second one.
            last.parts = [*(last.parts or []), t.Part(text=text)]
        else:
            self.history.append(t.Content(role="user", parts=[t.Part(text=text)]))


def gemini_from_env(model_override: str | None = None) -> GeminiBackend:
    api_key = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
    if not api_key:
        raise ModelError("GEMINI_API_KEY is not set (put it in agent/.env).")
    model = model_override or os.getenv("GEMINI_MODEL") or os.getenv("SENTINEL_MODEL")
    if not model:
        raise ModelError("GEMINI_MODEL is not set. Run `sentinel models` to list models your key can use.")
    temp = os.getenv("GEMINI_TEMPERATURE")
    fallbacks = [m.strip() for m in os.getenv("GEMINI_FALLBACK_MODELS", "").split(",") if m.strip()]
    return GeminiBackend(model, api_key, temperature=float(temp) if temp else None, fallback_models=fallbacks)


# --------------------------------------------------------------------------- Scripted (tests)

TurnFn = Callable[[list[tuple[ToolCall, dict]]], ModelTurn]


class ScriptedBackend:
    """Replays turns. Each item is a ModelTurn or a function of the last tool results."""

    name = "scripted"

    def __init__(self, turns: list[ModelTurn | TurnFn]):
        self.turns = list(turns)
        self.system = ""
        self.user = ""
        self.tools: list[ToolSpec] = []
        self.last_results: list[tuple[ToolCall, dict]] = []
        self.all_results: list[tuple[ToolCall, dict]] = []
        self.user_messages: list[str] = []

    def start(self, system: str, user: str, tools: list[ToolSpec]) -> None:
        self.system, self.user, self.tools = system, user, tools

    async def step(self) -> ModelTurn:
        if not self.turns:
            return ModelTurn(text="(script exhausted)")
        nxt = self.turns.pop(0)
        return nxt(self.last_results) if callable(nxt) else nxt

    def add_tool_results(self, results: list[tuple[ToolCall, dict]]) -> None:
        self.last_results = results
        self.all_results.extend(results)

    def add_user(self, text: str) -> None:
        self.user_messages.append(text)
