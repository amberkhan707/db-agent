"""HTTP acceptance on a scripted agent. No PostgreSQL or real model required."""
import asyncio
from contextlib import contextmanager
from time import sleep
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

from backend.agent import SessionKey
from backend.agent.results import ResultStore
from backend.api import BROWSER, COOKIE, create_app
from backend.tools.memory import MemoryResult, RecentChat
from backend.settings import load_settings
from backend.tools import ToolError
from backend.tools.historian import TableResult


class ScriptedAgent:
    def __init__(self):
        self.fixture = True
        self.settings = load_settings()
        self.clock = 0
        self.results = ResultStore(self.settings.agent, clock=lambda: self.clock)
        self.sessions = {}
        self.profiles = {}
        self.locked = set()
        self.stopped = False
        self.released = False

    def _bind(self, key):
        return SimpleNamespace(thread="internal-" + key.token)

    async def start_session(self, *, browser=None):
        key = SessionKey.new(browser=browser)
        self.sessions[key.token] = []
        self.profiles[key.token] = browser
        return key

    async def recent_sessions(self, key):
        if key.token in self.locked:
            raise ToolError("session_idle")
        return MemoryResult(revision=0, idle_remaining=899, chats=tuple(
            RecentChat(id=k, title=items[0]["question"]) for k, items in reversed(self.sessions.items())
            if self.profiles[k] == key.browser and items))

    async def browser_session(self, key, *, history=False):
        if key.token not in self.sessions or key.browser != self.profiles[key.token]:
            raise ToolError("session_unavailable")
        if key.token in self.locked:
            raise ToolError("session_idle")
        turns = list(self.sessions[key.token])
        return self._bind(key).thread, len(turns), 899, [dict(t) for t in turns] if history else []

    async def clear_session(self, key):
        self.results.clear_owner(self._bind(key).thread)
        del self.sessions[key.token]

    async def resume_session(self, key):
        if key.token not in self.sessions or key.browser != self.profiles[key.token]:
            raise ToolError("session_unavailable")
        self.locked.discard(key.token)

    async def ask(self, text, session, progress):
        owner = self._bind(session).thread
        progress("plan")
        if text == "wait":
            try:
                while not self.released:
                    await asyncio.sleep(.01)
            except asyncio.CancelledError:
                self.stopped = True
                raise
        if text == "failure":
            raise RuntimeError("private diagnostic")
        progress("publish")
        table = TableResult(columns=("asset", "number"), truncated=False, payload_bytes=0,
                            rows=tuple((f"INV{i:02d}", i) for i in range(25)))
        _, page = self.results.publish(table, owner=owner)
        progress("remember")
        self.sessions[session.token].append({"question": "Saved question", "message": "Query completed.", "status": "ok"})
        return SimpleNamespace(public=lambda: dict(status="ok", message="Query completed.", summary="25 rows",
                                                    sql="private SQL", owner=owner, **page.model_dump()),
                               revision=len(self.sessions[session.token]), calls=())


@contextmanager
def workspace():
    agent = ScriptedAgent()
    with TestClient(create_app(agent), base_url="http://127.0.0.1:8088",
                    headers={"x-db-agent": "1"}) as client:
        yield client, agent


def start(client):
    response = client.post("/api/session")
    assert response.is_success and COOKIE in client.cookies
    header = response.headers["set-cookie"].lower()
    assert "httponly" in header and "samesite=strict" in header and "path=/api/" in header
    assert client.cookies[BROWSER] not in response.text
    assert response.json()["current"] == client.cookies[COOKIE]
    return client.cookies[COOKIE]


def finish(client, text="Show analog data"):
    job = client.post("/api/queries", json={"question": text})
    assert job.status_code == 202
    for _ in range(40):
        current = client.get("/api/queries/" + job.json()["id"])
        if current.json()["status"] != "working":
            return current.json()
        sleep(.01)
    pytest.fail("Task did not finish")


def test_health_missing_session_origin_and_private_api():
    with workspace() as (client, _):
        assert client.get("/api/health").json()["ready"]
        assert client.get("/api/conversation").json()["has_session"] is False
        assert client.post("/api/queries", json={"question": "test"}).status_code == 401
        for headers in ({"origin": "https://invalid.example"}, {"host": "invalid.example"},
                        {"sec-fetch-site": "cross-site"}, {"x-db-agent": ""}):
            assert client.post("/api/session", headers=headers).status_code == 403
        assert client.get("/docs").status_code == 404


@pytest.mark.parametrize("payload", [
    '{"question":"hi","question":"SELECT"}', '{"question":"a","owner":"other"}', '{"question":true}',
    '{"question":1e999}', '{"question":"  "}', '{"question":"\\u0000"}', '{"question":"\\ud800"}',
    '{"question":"' + "a"*2049 + '"}', '{"question":"ok","fixture":true}',
])
def test_strict_body(payload):
    with workspace() as (client, _):
        start(client)
        result = client.post("/api/queries", headers={"content-type": "application/json"}, content=payload)
        assert result.status_code == 422


def test_job_labels_use_same_sql_boundary_as_graph():
    from backend.agent.plan import is_direct_sql

    with workspace() as (client, _):
        start(client)
        for text in ("sElEcT asset_id FROM lntds_assets", "DELETE FROM lntds_assets", "selective readings"):
            job = finish(client, "  " + text + "  ")
            assert is_direct_sql(text) == (text != "selective readings")
            assert job["question"] == ("SQL query" if is_direct_sql(text) else text)


def test_input_size_and_content_type():
    with workspace() as (client, _):
        assert client.post("/api/session", json={"owner": "other-user"}).status_code == 422
        assert COOKIE not in client.cookies
        assert client.post("/api/queries", content="test").status_code == 415
        assert client.post("/api/queries", headers={"content-type": "application/json"},
                           content=b"x"*65537).status_code == 413


def test_answer_access_result_view_csv_expiry_and_public_fields():
    with workspace() as (client, agent):
        token = start(client)
        result = finish(client, "SELECT asset_id FROM lntds_assets")
        assert token not in str(result) and "SELECT" not in str(result) and "private" not in str(result)
        assert result["question"] == "SQL query" and len(result["rows"]) == 10 and result["returned_rows"] == 25
        assert client.get("/api/conversation").json()["turns"][0]["job"] == result["id"]
        url = "/api/results/" + result["result_id"]
        page = client.post(url + "/page", json={"filters": {"asset": "inv1"}, "sort_by": "number", "descending": True})
        assert page.json()["matched_rows"] == 10 and page.json()["rows"][0] == ["INV19", 19]
        assert client.post(url+"/page", json={"page": 3}).json()["rows"][-1] == ["INV24", 24]
        assert client.post(url+"/page", json={"page": 4}).status_code == 422
        assert client.post(url+"/page", json={"sort_by": "secret"}).status_code == 422
        csv = client.get(url+"/csv")
        assert len(csv.content.splitlines()) == 26 and csv.headers["cache-control"] == "no-store"
        assert len(csv.content) == result["csv_bytes"] and "attachment" in csv.headers["content-disposition"]
        agent.clock = 1800
        assert client.get(url+"/csv").status_code == client.post(url+"/page", json={}).status_code == 404
        expired = client.get("/api/queries/"+result["id"]).json()
        assert expired["status"] == "expired" and "rows" not in expired and "summary" not in expired


def test_other_cookie_cannot_access_or_cancel_and_clear_revokes():
    with workspace() as (client, agent):
        first = start(client)
        result = finish(client)
        path = "/api/queries/" + result["id"]
        data = "/api/results/" + result["result_id"]
        second = start(client)
        assert first != second and not client.get("/api/conversation").json()["turns"]
        assert client.get(path).status_code == client.post(path+"/cancel").status_code == 404
        assert client.get(data+"/csv").status_code == client.post(data+"/page", json={}).status_code == 404
        assert client.delete("/api/session").status_code == 200
        assert COOKIE not in client.cookies and second not in agent.sessions
        assert client.get(data+"/csv").status_code == 401
        assert first in agent.sessions


def test_idle_blocks_existing_job_and_download_until_resume():
    with workspace() as (client, agent):
        key = start(client)
        answer = finish(client)
        agent.locked.add(key)
        for url in ["/api/conversation", "/api/sessions", "/api/queries/"+answer["id"], "/api/results/"+answer["result_id"]+"/csv"]:
            assert client.get(url).status_code == 423
        assert client.post("/api/session/resume").status_code == 200
        assert client.get("/api/conversation").json()["turns"]
        assert client.delete("/api/session").is_success and not agent.results._entries


def test_recents_restore_previous_result_and_clear_only_selected_chat():
    with workspace() as (client, _):
        assert client.get("/api/sessions").json()["chats"] == []
        first = start(client)
        browser = client.cookies[BROWSER]
        assert all(c.expires for c in client.cookies.jar)
        job = finish(client)
        second = start(client)
        assert client.cookies[BROWSER] == browser
        recent = client.get("/api/sessions")
        assert browser not in recent.text and "private SQL" not in recent.text
        assert recent.json() == {"current": second, "idle_seconds": 899,
                                 "chats": [{"id": first, "title": "Saved question"}]}
        stale = {"X-DB-Chat": first}
        assert client.delete("/api/session", headers=stale).status_code == 409
        assert client.post("/api/queries", json={"question": "hello"}, headers=stale).status_code == 409
        finish(client)
        switch = f"/api/sessions/{first}/select"
        assert client.post(switch, json={"owner": "other"}).status_code == 422
        assert client.post(switch).is_success
        assert client.get("/api/conversation").json()["turns"][0]["job"] == job["id"]
        assert client.get("/api/results/"+job["result_id"]+"/csv").is_success
        assert client.delete("/api/session").is_success
        assert [c["id"] for c in client.get("/api/sessions").json()["chats"]] == [second]
        assert client.post(switch).status_code == 404
        assert client.post(f"/api/sessions/{second}/select").is_success


def test_another_browser_cannot_list_or_select_by_chat_id():
    with workspace() as (client, _):
        chat = start(client)
        finish(client)
        client.cookies.clear()
        assert client.post(f"/api/sessions/{chat}/select").status_code == 404
        other = start(client)
        assert client.get("/api/sessions").json()["chats"] == []
        assert client.post(f"/api/sessions/{chat}/select").status_code == 404
        assert client.cookies[COOKIE] == other


def test_cancel_active_task_while_other_work_is_blocked():
    with workspace() as (client, agent):
        start(client)
        job = client.post("/api/queries", json={"question": "wait"}).json()
        url = "/api/queries/" + job["id"]
        active = client.get("/api/conversation").json()["active"]
        assert active["progress"] == "Understanding your question" and active["can_cancel"]
        assert client.post("/api/queries", json={"question": "next"}).status_code == 409
        assert client.delete("/api/session").status_code == client.post("/api/session").status_code == 409
        assert client.post(f"/api/sessions/{client.cookies[COOKIE]}/select").status_code == 409
        assert client.post(url+"/cancel").json()["status"] == "cancelled" and agent.stopped
        assert client.post(url+"/cancel").status_code == 409
        assert not client.get("/api/conversation").json()["turns"]
        assert finish(client)["status"] == "ok"


def test_failure_is_sanitized():
    with workspace() as (client, _):
        start(client)
        result = finish(client, "failure")
        assert result["status"] == "failed" and "private" not in str(result)


def test_independent_ui_cors_only_accepts_configured_origin(monkeypatch):
    monkeypatch.setenv("UI_PORT", "8888")
    with workspace() as (client, _):
        headers = {"origin": "http://127.0.0.1:8888", "sec-fetch-site": "same-site"}
        preflight = client.options("/api/session", headers={
            **headers, "access-control-request-method": "POST", "access-control-request-headers": "x-db-agent,content-type"})
        assert preflight.is_success and preflight.headers["access-control-allow-origin"] == headers["origin"]
        response = client.post("/api/session", headers=headers)
        assert response.is_success and response.headers["access-control-allow-credentials"] == "true"
        for invalid in ["http://127.0.0.1:9999", "http://localhost:8888", "null", "https://invalid.example"]:
            denied = client.delete("/api/session", headers={**headers, "origin": invalid})
            assert denied.status_code == 403 and "access-control-allow-origin" not in denied.headers


def test_web_server_works_without_agent_or_secret_files():
    from backend.web import API_PORT, app
    with TestClient(app, base_url="http://127.0.0.1:8888") as client:
        response = client.get("/")
        assert response.is_success and "NeuralGrid AI Historian Agent" in response.text
        assert f"http://127.0.0.1:{API_PORT}" in response.headers["content-security-policy"]
        assert set(client.get("/ui/config.json").json()) == {"api_port", "digital_energy_logo", "neuralgrid_logo"}
        assert client.get("/ui/styles.css").status_code == 200
        for path in ("/api/health", "/backend/main.py", "/.env", "/ui/%2e%2e/.env", "/config/services.env"):
            assert client.get(path).status_code == 404
