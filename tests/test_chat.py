"""Real SDK, ASGI and PostgreSQL. Only provider HTTP and Mem0 are simulated."""

import asyncio
import json
import os
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from openai import AsyncOpenAI
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from por import db, models
from por.api import app
from por.data_platform import evidence
from por.sessions import sdk_session

ALICE = {"Authorization": "Bearer alice-development-token"}
BOB = {"Authorization": "Bearer bob-development-token"}


class Provider:
    def __init__(self):
        self.requests = []
        self.responses = []
        self.started = asyncio.Event()

    def client(self, settings):
        return AsyncOpenAI(
            api_key="fixture",
            max_retries=0,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(self.respond)),
        )

    async def respond(self, request):
        body = json.loads(request.content)
        self.requests.append(body)
        value = self.responses.pop(0)
        if value is None:
            return httpx.Response(503, json={"error": {"message": "unavailable"}})
        if value == "block":
            self.started.set()
            await asyncio.Event().wait()
        finish = "stop"
        calls = None
        if isinstance(value, dict):
            msg = dict(role="assistant", content=value.get("content"))
            calls = value.get("tools")
        elif isinstance(value, list):
            msg = dict(role="assistant", content=None)
            calls = value
        else:
            msg = dict(role="assistant", content=value)
        if calls is not None:
            finish = "tool_calls"
            msg.update(
                tool_calls=[
                    dict(
                        id="call_" + name,
                        type="function",
                        function=dict(name=name, arguments=json.dumps(args)),
                    )
                    for name, args in calls
                ],
            )
        meta = dict(id="fixture", model=body["model"], created=100)
        usage = dict(prompt_tokens=10, completion_tokens=2, total_tokens=12)
        if not body.get("stream"):
            return httpx.Response(
                200,
                json=dict(
                    **meta,
                    object="chat.completion",
                    choices=[dict(index=0, finish_reason=finish, message=msg)],
                    usage=usage,
                ),
            )
        assert body["stream_options"]["include_usage"]
        for i, call in enumerate(msg.get("tool_calls", [])):
            call["index"] = i
        chunks = [
            dict(choices=[dict(index=0, finish_reason=None, delta=msg)]),
            dict(choices=[dict(index=0, finish_reason=finish, delta={})]),
            dict(choices=[], usage=usage),
        ]
        stream = (
            "".join(
                "data: "
                + json.dumps(dict(**meta, object="chat.completion.chunk", **chunk))
                + "\n\n"
                for chunk in chunks
            )
            + "data: [DONE]\n\n"
        )
        return httpx.Response(
            200, headers={"Content-Type": "text/event-stream"}, text=stream
        )


@pytest.fixture(scope="module")
def database():
    if not os.environ.get("POR_TEST_DATABASE_URL"):
        pytest.skip("requires a PostgreSQL test server")
    url = make_url(os.environ["POR_TEST_DATABASE_URL"])
    name = "grow_test_" + uuid4().hex[:12]
    admin = create_engine(url, isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text(f'CREATE DATABASE "{name}"'))
    try:
        yield url.set(database=name).render_as_string(hide_password=False)
    finally:
        with admin.connect() as c:
            c.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
        admin.dispose()


@pytest.fixture
def service(monkeypatch, database, tmp_path):
    monkeypatch.setenv("POR_DATABASE_URL", database)
    monkeypatch.setenv("POR_WORKSPACE_DIR", str(tmp_path / "workspace"))
    monkeypatch.setenv(
        "POR_API_TOKENS",
        json.dumps(
            {"alice": ALICE["Authorization"][7:], "bob": BOB["Authorization"][7:]}
        ),
    )
    monkeypatch.setenv("POR_ENABLE_MEMORY", "false")
    monkeypatch.setenv("POR_ENABLE_TAVILY", "false")
    monkeypatch.setenv("POR_RECENT_TURNS", "1")
    monkeypatch.setenv("POR_SUMMARY_THRESHOLD_CHARS", "1")
    provider = Provider()
    monkeypatch.setattr(models, "model_client", provider.client)
    with TestClient(app, headers=ALICE) as client:
        sid = client.post("/sessions").json()["session_id"]
        yield client, sid, provider
    db.engine().dispose()


def body(sid, message="hello", stream=False):
    return dict(session_id=sid, request_id=str(uuid4()), message=message, stream=stream)


def frames(response):
    assert response.status_code == 200
    return [
        (event[7:], json.loads(data[6:]))
        for event, data in [
            item.splitlines() for item in response.text.strip().split("\n\n")
        ]
    ]


def names(request):
    return {t["function"]["name"] for t in request.get("tools", [])}


def test_model_failure_does_not_log_provider_detail(service, monkeypatch, caplog):
    client, sid, _ = service

    def fail(settings):
        raise RuntimeError("private-provider-detail")

    monkeypatch.setattr(models, "model_client", fail)
    response = client.post("/chat", json=body(sid))
    assert response.status_code == 502
    assert "RuntimeError" in caplog.text
    assert "private-provider-detail" not in caplog.text + response.text


def test_routing_isolation_native_history_and_rolling_summary(service):
    c, sid, p = service
    path = f"/sessions/{sid}"
    assert c.get(path + "/history", headers=BOB).status_code == 404
    assert c.delete(path, headers=BOB).status_code == 404
    assert c.get("/sessions", headers=BOB).json() == []
    assert c.post("/chat", json=body(sid), headers=BOB).status_code == 404
    assert c.post("/chat", json={**body(sid), "user_id": "bob"}).status_code == 422
    p.responses = [
        '{"route":"learning"}',
        "first",
        '{"route":"career"}',
        "second",
        "invalid",
        "short1",
        "third",
        None,
        "short2",
        "fourth",
        '{"route":"manager"}',
        None,
        "fifth",
    ]
    first = body(sid, "teach")
    r = c.post("/chat", json=first).json()
    assert r["agent"] == "learning" and r["usage"]["total_tokens"] == 24
    assert c.post("/chat", json=first).status_code == 409
    assert c.get("/runs/" + r["run_id"], headers=BOB).status_code == 404
    assert c.get("/runs/" + r["run_id"]).json()["status"] == "completed"
    stream = frames(c.post("/chat", json=body(sid, "job", True)))
    assert stream[-1][1]["agent"] == "career"
    assert stream[-1][1]["usage"]["total_tokens"] == 24
    assert [m["text"] for k, m in stream if k == "delta"] == ["second"]
    for n in range(3):
        assert (
            c.post("/chat", json=body(sid, "again" + str(n))).json()["agent"]
            == "manager"
        )
    router = p.requests[4]
    assert not names(router)
    assert "first" not in str(router) and "second" in str(router)
    assert "first" in str(p.requests[5]) and "second" not in str(p.requests[5])
    assert "short1" in str(p.requests[6]) and "second" in str(p.requests[6])
    assert "short1" in str(p.requests[8]) and "first" not in str(p.requests[8])
    assert "short2" in str(p.requests[-1]) and "third" in str(p.requests[-1])
    assert len(c.get(path + "/history").json()) == 10
    with db.engine().connect() as conn:
        row = conn.execute(
            text(
                "select boundary,summary from por_app.growth_sessions where session_id=:id"
            ),
            {"id": sid},
        ).one()
        assert row == (4, "short2")
        assert (
            conn.scalar(
                text("select count(*) from grow_sdk_messages where session_id=:id"),
                {"id": sid},
            )
            == 10
        )
    assert c.delete(path).status_code == 204
    assert c.get(path + "/history").status_code == 404
    assert c.get("/runs/" + r["run_id"]).status_code == 404


def test_sdk_handoff_and_parallel_delegation(service):
    c, sid, p = service
    p.responses = [
        '{"route":"learning"}',
        [("transfer_to_manager", {})],
        [("ask_learning", {"input": "teach"}), ("ask_career", {"input": "job"})],
        "child1",
        "child2",
        "integrated",
    ]
    events = frames(c.post("/chat", json=body(sid, "mixed", True)))
    assert [d["agent"] for k, d in events if k == "agent"] == ["learning", "manager"]
    assert [d["text"] for k, d in events if k == "delta"] == ["integrated"]
    assert events[-1][0] == "done"
    result = events[-1][1]
    assert result["usage"]["tool_calls"] == 2 and result["usage"]["total_tokens"] == 72
    assert {"ask_learning", "ask_career"} <= names(p.requests[2])
    assert all("transfer_to_manager" not in names(req) for req in p.requests[3:])
    assert len(c.get(f"/sessions/{sid}/history").json()) == 2

    async def raw():
        return await sdk_session(app.state.store.engine, sid).get_items()

    items = c.portal.call(raw)
    assert [i.get("role") for i in items if "role" in i] == ["user", "assistant"]
    assert len([i for i in items if i.get("type") == "function_call_output"]) == 3
    p.responses = ['{"route":"manager"}', [("transfer_to_career", {})], "career answer"]
    assert c.post("/chat", json=body(sid)).json()["agent"] == "career"
    assert "child1" not in str(p.requests[6])
    assert "transfer_to_manager" not in names(p.requests[-1])


def test_failure_disconnect_and_scoped_evidence(service):
    c, sid, p = service
    # Fail after a handoff so the SDK has already saved intermediate items.
    p.responses = ['{"route":"career"}', [("transfer_to_manager", {})], None]
    failed = frames(c.post("/chat", json=body(sid, stream=True)))
    assert failed[-1][0] == "error"
    rid = failed[0][1]["run_id"]
    assert c.get("/runs/" + rid).json()["status"] == "failed"

    async def disconnect():
        p.responses = ['{"route":"learning"}', "block"]
        sent = []
        incoming = [
            dict(type="http.request", body=json.dumps(body(sid, stream=True)).encode())
        ]

        async def receive():
            if incoming:
                return incoming.pop()
            await asyncio.wait_for(p.started.wait(), 5)
            return {"type": "http.disconnect"}

        async def send(event):
            sent.append(event)

        await app(
            dict(
                type="http",
                method="POST",
                path="/chat",
                query_string=b"",
                scheme="http",
                headers=[
                    (b"authorization", ALICE["Authorization"].encode()),
                    (b"content-type", b"application/json"),
                ],
                http_version="1.1",
                asgi={"spec_version": "2.3"},
            ),
            receive,
            send,
        )
        start = next(e["body"] for e in sent if b"event: start" in e.get("body", b""))
        return json.loads(start.splitlines()[1][6:])["run_id"]

    rid = c.portal.call(disconnect)
    row = c.get("/runs/" + rid).json()
    assert row["status"] == "cancelled"
    assert row["usage"]["receipts"][-1]["status"] == "unconfirmed"
    assert c.get(f"/sessions/{sid}/history").json() == []

    async def check():
        from fastapi import HTTPException

        from por.config import Settings

        store = app.state.store
        async with store.claim("alice", sid, str(uuid4()), Settings.from_env()) as turn:
            with pytest.raises(HTTPException) as err:
                async with store.claim("alice", sid, str(uuid4()), Settings.from_env()):
                    pytest.fail()
            assert err.value.status_code == 409
            record = evidence.record_result("tool_output", "title", "raw", "fixture")
            run = turn.memory
            run.save([record])
            assert run.records([record.id]) == [record]
            for owner, session, run_id in [
                ("bob", sid, run.run_id),
                ("alice", "other", run.run_id),
                ("alice", sid, rid),
            ]:
                with db.engine().connect() as conn, pytest.raises(LookupError):
                    evidence.read_records(conn, run_id, session, owner, [record.id])

    c.portal.call(check)
    assert c.delete(f"/sessions/{sid}").status_code == 204


def test_memories_are_model_input_only(service, monkeypatch):
    c, sid, p = service

    class Memory:
        def __init__(self):
            self.loaded = 0
            self.updates = []

        async def load(self, _run, _message=None):
            self.loaded += 1
            return {
                "profile": "# 用户画像\n喜欢几何",
                "progress": "# 进展\n学过三角形",
                "chars": 24,
            }

        async def update(self, _run, message, answer, _history, _stats):
            self.updates.append((message, answer))
            raise RuntimeError()

    memory = Memory()
    monkeypatch.setenv("POR_ENABLE_MEMORY", "true")
    monkeypatch.setattr(app.state, "memory", memory)
    p.responses = ['{"route":"learning"}', "two triangles"]
    result = c.post("/chat", json=body(sid, "example")).json()
    assert result["answer"] == "two triangles"
    assert result["status"] == "completed"
    assert result["usage"]["memory"]["read"] == {"chars": 24}
    assert result["usage"]["memory"]["update"] == {"error": "RuntimeError"}
    assert memory.loaded == 1 and memory.updates == [("example", "two triangles")]
    assert "喜欢几何" not in str(p.requests[0])
    assert "喜欢几何" in str(p.requests[1])
    assert {"list_files", "search_files", "read_file", "write_file", "edit_file"} <= (
        names(p.requests[1])
    )
    assert "喜欢几何" not in c.get(f"/sessions/{sid}/history").text


def test_wiki_write_does_not_preempt_streamed_answer(service):
    c, sid, p = service
    answer = "星港计划由数智中心发起，平台架构师为顾清。"
    note = "✅ 已成功创建 Wiki 页面 wiki/star_port.md，后续可随时查阅。"
    page = (
        "---\ntitle: 星港计划\nsummary: 平台架构师\n---\n\n"
        "# 星港计划\n\n由数智中心发起，平台架构师为顾清。\n"
    )
    p.responses = [
        '{"route":"manager"}',
        {
            "content": answer,
            "tools": [("write_file", {"path": "wiki/star_port.md", "content": page})],
        },
        note,
    ]
    events = frames(c.post("/chat", json=body(sid, "把星港计划的结论整理到 Wiki", True)))
    deltas = [d["text"] for k, d in events if k == "delta"]
    assert "".join(deltas) == answer
    assert not any("Wiki 页面" in delta for delta in deltas)
    assert not any(kind == "reset" for kind, _ in events)
    done = events[-1][1]
    assert events[-1][0] == "done" and done["answer"] == answer
    assert done["wiki_updates"][0]["path"] == "star_port.md"
    history = c.get(f"/sessions/{sid}/history").json()
    assert [m["content"] for m in history if m["role"] == "assistant"] == [answer]
    assert c.get("/wiki/pages/star_port.md").status_code == 200


def test_streamed_citations_match_final_answer_and_history(service):
    c, sid, p = service
    p.responses = ['{"route":"learning"}', "HTTP 缓存是复用响应的机制 [KB-3f9a1c2b]。"]
    events = frames(c.post("/chat", json=body(sid, "什么是 HTTP 缓存？", True)))
    visible = ""
    for kind, data in events:
        if kind == "reset":
            visible = ""
        elif kind == "delta":
            visible += data["text"]
    done = events[-1][1]
    assert done["answer"] == visible == "HTTP 缓存是复用响应的机制 。"
    assert "3f9a1c2b" not in done["answer"]
    assert done["citations"] == {"cited": [], "invalid": ["kb-3f9a1c2b"]}
    history = c.get(f"/sessions/{sid}/history").json()
    assert history[-1]["content"] == done["answer"]
