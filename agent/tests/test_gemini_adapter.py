"""Exercise GeminiBackend against the real google-genai types, with only the HTTP call faked.

This proves the adapter builds valid FunctionDeclarations from MCP schemas, disables automatic
function calling, returns FunctionResponses with matching ids, and retries on 429 - without
network access or an API key. Live behaviour still has to be checked with a real key.
"""
import asyncio
import pytest

from google.genai import errors, types

from sentinel.agent import RunOptions, Sentinel
from sentinel.llm import GeminiBackend
from tests.conftest import requires_node_modules


def model_call(name, args, cid):
    return types.GenerateContentResponse(candidates=[types.Candidate(content=types.Content(
        role="model", parts=[types.Part(function_call=types.FunctionCall(name=name, args=args, id=cid))]))])


@requires_node_modules
def test_gemini_backend_drives_mcp_tools(nexus_repo, tmp_path, monkeypatch):
    backend = GeminiBackend("gemini-test-model", api_key="fake-key", max_retries=2)
    seen = {"configs": [], "contents": []}
    script = iter(["429", "inspect", "read", "plan+propose", "finish"])

    async def fake_generate_content(*, model, contents, config):
        seen["configs"].append(config)
        seen["contents"].append(list(contents))
        step = next(script)
        if step == "429":
            raise errors.APIError(429, {"error": {"code": 429, "message": "rate limited",
                                                  "status": "RESOURCE_EXHAUSTED"}})
        if step == "inspect":
            return model_call("inspect_project", {}, "call-1")
        if step == "read":
            return model_call("read_file", {"path": "src/styles.css"}, "call-2")
        if step == "plan+propose":
            fr = contents[-1].parts[0].function_response
            assert fr.id == "call-2" and fr.name == "read_file"
            css = fr.response["content"] + "\n.stat-card{gap:6px}\n"
            return types.GenerateContentResponse(candidates=[types.Candidate(content=types.Content(role="model", parts=[
                types.Part(function_call=types.FunctionCall(name="submit_plan", id="call-3", args={
                    "understanding": "Compact the cards", "risk_assessment": "low",
                    "steps": [{"action": "edit css", "files": ["src/styles.css"]}]})),
                types.Part(function_call=types.FunctionCall(name="propose_file_change", id="call-4", args={
                    "path": "src/styles.css", "content": css, "reason": "compact"})),
            ]))])
        return model_call("finish", {"outcome": "completed", "summary": "done"}, "call-5")

    async def no_sleep(_):
        return None

    monkeypatch.setattr(backend.client.aio.models, "generate_content", fake_generate_content)
    monkeypatch.setattr(asyncio, "sleep", no_sleep)

    report = asyncio.run(Sentinel(backend, options=RunOptions(runs_dir=tmp_path / "runs")).run("compact", nexus_repo))

    assert report.outcome == "completed", report.summary
    cfg = seen["configs"][0]
    assert cfg.automatic_function_calling.disable is True
    names = {d.name for d in cfg.tools[0].function_declarations}
    assert {"inspect_project", "read_file", "propose_file_change", "submit_plan", "finish"} <= names
    rf = next(d for d in cfg.tools[0].function_declarations if d.name == "read_file")
    assert rf.parameters_json_schema["required"] == ["path"]
    # two function responses in one user turn, ids preserved, in order
    last = seen["contents"][-1][-1]
    assert last.role == "user" and [p.function_response.id for p in last.parts] == ["call-3", "call-4"]
    assert len(seen["configs"]) == 5   # 1 rate-limited attempt + 4 successful turns


def test_gemini_backend_falls_back_when_primary_overloaded(monkeypatch):
    backend = GeminiBackend("primary-model", api_key="fake-key", max_retries=1,
                            fallback_models=["primary-model", "backup-model"])
    assert backend.fallback_models == ["backup-model"]   # primary is never its own fallback
    backend.start("sys", "goal", [])
    calls = []

    async def fake_generate_content(*, model, contents, config):
        calls.append(model)
        if model == "primary-model":
            raise errors.APIError(503, {"error": {"code": 503, "message": "high demand", "status": "UNAVAILABLE"}})
        return model_call("finish", {"outcome": "completed", "summary": "done"}, "call-1")

    async def no_sleep(_):
        return None

    monkeypatch.setattr(backend.client.aio.models, "generate_content", fake_generate_content)
    monkeypatch.setattr(asyncio, "sleep", no_sleep)

    turn = asyncio.run(backend.step())
    assert turn.calls[0].name == "finish"
    assert calls == ["primary-model", "primary-model", "backup-model"]   # retries spent, then one switch
    assert backend.name == "gemini:backup-model"
    assert backend.model_switches == [{"from": "primary-model", "to": "backup-model", "reason": "HTTP 503"}]


def test_gemini_backend_does_not_fall_back_on_client_errors(monkeypatch):
    from sentinel.llm import ModelError
    backend = GeminiBackend("primary-model", api_key="fake-key", max_retries=0, fallback_models=["backup-model"])
    backend.start("sys", "goal", [])

    async def fake_generate_content(*, model, contents, config):
        raise errors.APIError(404, {"error": {"code": 404, "message": "not found", "status": "NOT_FOUND"}})

    monkeypatch.setattr(backend.client.aio.models, "generate_content", fake_generate_content)
    with pytest.raises(ModelError) as exc:
        asyncio.run(backend.step())
    assert exc.value.code == 404 and backend.model == "primary-model"
