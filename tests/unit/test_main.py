import json

import pytest

from backend import main
from backend.llm import provider
from backend.llm.client import LLMReply
from backend.settings import Secrets


def test_default_is_offline(monkeypatch, capsys):
    monkeypatch.setattr(main, "load_secrets", lambda: pytest.fail("Unexpected credential access"))
    assert main.main([]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "config": "pass", "databases": {"status": "not_run"}, "llm": {"status": "not_run"},
    }


def test_invalid_config_exits_nonzero(tmp_path, capsys):
    assert main.main(["--config-dir", str(tmp_path)]) == 1
    assert json.loads(capsys.readouterr().out)["config"] == "fail"


def test_missing_secrets_cannot_connect(monkeypatch, capsys):
    monkeypatch.setattr(main, "load_secrets", Secrets)
    assert main.main(["--check-db", "--check-llm", "planner"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert "HISTORIAN_DB_USER" in report["databases"]["error"]
    assert "LLM_API_KEY" in report["llm"]["error"]


@pytest.mark.parametrize(("reply", "status"), [
    (LLMReply("OK"), "pass"),
    (LLMReply("NO"), "unexpected_reply"),
    (LLMReply("OK", finish_reason="length"), "unexpected_reply"),
    (None, "fail"),
])
def test_probe_checks_response_without_leaking_data(reply, status, monkeypatch, capsys):
    monkeypatch.setattr(main, "load_secrets", lambda: Secrets(LLM_API_KEY="never-log-this"))

    class Fake:
        def complete(self, system, user):
            if reply is None:
                raise RuntimeError("never-log-this")
            return reply

    def build(profile, key):
        client = Fake()
        client.model_name = f"{profile.provider}:{profile.model}"
        return client

    monkeypatch.setattr(provider, "build_llm_client", build)
    code = main.main(["--check-llm", "planner"])
    out = capsys.readouterr().out
    assert code == int(status != "pass")
    assert "never-log-this" not in out
    assert json.loads(out)["llm"]["status"] == status
