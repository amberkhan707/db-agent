"""Exercise the installed LangChain/OpenAI stack with intercepted HTTP. No API key required."""
import json
from importlib import import_module

from pydantic import SecretStr

from backend.llm.client import LLMReply
from backend.llm.provider import build_llm_client
from backend.settings import load_settings


def test_openai_compatible_transport(monkeypatch):
    calls = []
    profile = load_settings().llm.planner.model_copy(update={"base_url": "https://fixture.invalid/v1"})

    def intercept(request, **kwargs):
        # OpenAI SDK versions can use either httpx or httpx2.
        httpx = import_module(type(request).__module__.split(".")[0])
        assert str(request.url) == "https://fixture.invalid/v1/chat/completions"
        assert request.headers["authorization"] == "Bearer offline"
        payload = json.loads(request.content)
        calls.append(payload)
        assert payload["model"] == profile.model
        assert [m["role"] for m in payload["messages"]] == ["system", "user"]
        return httpx.Response(200, request=request, json={
            "id": "fixture", "object": "chat.completion", "created": 42, "model": profile.model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "OK"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 3, "total_tokens": 23},
        })

    client = build_llm_client(profile, SecretStr("offline"))
    monkeypatch.setattr(client._model.root_client._client, "send", intercept)
    assert client.complete("Fixed instruction", "Fixed request") == LLMReply("OK", 20, 3, "stop")
    assert len(calls) == 1
