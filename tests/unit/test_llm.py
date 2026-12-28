import json
from decimal import Decimal
from types import SimpleNamespace

import pytest
from pydantic import SecretStr, ValidationError

from backend.llm import provider
from backend.llm.client import LLMReply, measured_call
from backend.settings import ConfigurationError, load_settings
from evals.harness.__main__ import evaluate


@pytest.mark.parametrize("purpose", ["planner", "sql_generator", "summarizer"])
def test_provider_factory_and_accounting(monkeypatch, purpose):
    profile = load_settings().llm.select(purpose)
    profile = profile.model_copy(update={"base_url": "https://example.test/v1/chat/completions/"})
    calls = []

    def init(name, **kwargs):
        assert name == profile.model
        assert kwargs["model_provider"] == "openai"
        assert kwargs["base_url"] == "https://example.test/v1"
        assert kwargs["api_key"] == "fixture"
        assert kwargs["max_tokens"] == profile.max_output_tokens
        assert kwargs["max_retries"] == 0

        def invoke(messages):
            calls.append([m.content for m in messages])
            return SimpleNamespace(content=[{"type": "text", "text": "OK"}],
                                   usage_metadata={"input_tokens": 1000, "output_tokens": 100},
                                   response_metadata={"finish_reason": "stop"})

        return SimpleNamespace(invoke=invoke)

    monkeypatch.setattr(provider, "init_chat_model", init)
    client = provider.build_llm_client(profile, SecretStr("fixture"))
    reply, metrics = measured_call(client, profile, "system", "user")
    assert calls == [["system", "user"]]
    assert reply == LLMReply("OK", 1000, 100, "stop")
    assert metrics.latency_ms >= 0 and metrics.projected_usd == Decimal("0.0002")


def test_no_implicit_fallback_to_sdk(monkeypatch):
    profile = load_settings().llm.planner
    monkeypatch.setenv("OPENAI_API_KEY", "unrelated")
    with pytest.raises(ConfigurationError):
        provider.build_llm_client(profile, SecretStr(""))
    with pytest.raises(ValidationError):
        provider.build_llm_client(profile.model_copy(update={"temperature": 8}), SecretStr("test"))


def test_no_model_mixup():
    with pytest.raises(ValueError, match="does not match"):
        measured_call(SimpleNamespace(model_name="wrong"), load_settings().llm.planner, "s", "u")


@pytest.mark.parametrize("bad", [
    {"text": " "}, {"input_tokens": "100"}, {"input_tokens": False},
    {"output_tokens": -1}, {"finish_reason": 1},
])
def test_reply_validation(bad):
    with pytest.raises(ValueError):
        LLMReply(**{"text": "valid", **bad})


def test_harness_catches_wrong_rate_and_duplicate_case_ids(tmp_path):
    profiles = load_settings().llm
    assert evaluate(profiles)["passed"] == 8
    planner = profiles.planner.model_copy(update={"output_usd_per_million": 5.0})
    result = evaluate(profiles.model_copy(update={"planner": planner}))
    assert result["passed"] < result["total"]
    assert result["real_llm_calls"] == 0
    data = tmp_path / "bad.json"
    case = dict(id="duplicate", purpose="planner", input_tokens=1, output_tokens=0, expected="0")
    data.write_text(json.dumps({"cases": [case, case]}))
    with pytest.raises(ValueError, match="Duplicate"):
        evaluate(profiles, data)
