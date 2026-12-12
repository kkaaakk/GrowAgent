"""Focused PostgreSQL contracts exercised through HTTP commands and real worker processes."""

import json
import os
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Lock, Thread
from time import monotonic, sleep
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from por import runs
from por.api import app

pytestmark = pytest.mark.skipif(
    not os.environ.get("POR_TEST_DATABASE_URL"),
    reason="requires a PostgreSQL test server",
)
ALICE = {"Authorization": "Bearer local-alice-test-token"}
BOB = {"Authorization": "Bearer local-bobby-test-token"}
_WORKER = """
import sys
from openai import AsyncOpenAI
from por import runtime
from por.workflow import run_worker
runtime.model_client = lambda settings: AsyncOpenAI(
    base_url=sys.argv[1], api_key='local-fixture-token', timeout=30, max_retries=0,
)
run_worker('phase02-test-worker')
"""


@dataclass
class Gate:
    component: str
    entered: Event = field(default_factory=Event)
    release: Event = field(default_factory=Event)


class ReplayProvider:
    def __init__(self):
        self.calls = Counter()
        self.models = []
        self.lock = Lock()
        self.gate = None

    def block(self, component):
        self.gate = Gate(component)
        return self.gate

    def reply(self, payload):
        system = payload["messages"][0]["content"]
        names = {tool["function"]["name"] for tool in payload.get("tools", [])}
        has_tool = any(message["role"] == "tool" for message in payload["messages"])
        content = None
        functions = []
        if "你负责规划企业舆情研究" in system:
            component = "plan"
            prompt = json.loads(payload["messages"][-1]["content"])
            ask = (
                "澄清合同" in prompt["question"]
                and prompt["may_ask"]
                and not prompt["replies"]
            )
            content = json.dumps(
                {
                    "action": "ask_user",
                    "questions": [{"id": "scope", "text": "优先核对什么？"}],
                    "brief_md": "",
                }
                if ask
                else {
                    "action": "ready",
                    "questions": [],
                    "brief_md": "# Brief\n核对西贝事件的公开时间线与合成响应措施。",
                },
                ensure_ascii=False,
            )
        elif "你负责企业突发舆情研究" in system:
            component = "manager_final" if has_tool else "manager_dispatch"
            if has_tool:
                assert not names
                content = "公开材料 [WEB-01]，合成响应依据 [KB-01]。"
            else:
                assert names == {"research_public_web", "research_knowledge_base"}
                functions = [
                    ("research_public_web", {"input": "核对公开事件"}),
                    ("research_knowledge_base", {"input": "取合成规程"}),
                ]
        elif "你负责网络检索" in system:
            component = "public_final" if has_tool else "public_lookup"
            if has_tool:
                assert not names
                content = "公开材料记载了争议起点。[WEB-01]"
            else:
                assert names == {"search_public_evidence"}
                functions = [("search_public_evidence", {"topic": "all"})]
        elif "你负责知识库检索" in system:
            component = "knowledge_final" if has_tool else "knowledge_lookup"
            if has_tool:
                assert not names
                content = "合成企业内部资料供演练。[KB-01]"
            else:
                assert names == {"search_knowledge_evidence"}
                functions = [("search_knowledge_evidence", {"topic": "all"})]
        else:
            component = "report"
            assert not names and "证据记录" in payload["messages"][-1]["content"]
            content = (
                "# 西贝舆情报告\n公开争议见 [WEB-01]。合成企业内部资料见 [KB-01]。"
            )

        with self.lock:
            self.calls[component] += 1
            self.models.append(payload["model"])
            number = sum(self.calls.values())
            gate = self.gate
            if gate and gate.component == component and not gate.entered.is_set():
                gate.entered.set()
            else:
                gate = None
        if gate:
            assert gate.release.wait(25), f"test did not release {component}"
        message = {"role": "assistant", "content": content}
        if functions:
            message["tool_calls"] = [
                {
                    "id": f"call_{number}_{index}",
                    "type": "function",
                    "function": {
                        "name": name,
                        "arguments": json.dumps(args, ensure_ascii=False),
                    },
                }
                for index, (name, args) in enumerate(functions)
            ]
        return {
            "id": f"chatcmpl-{number}",
            "object": "chat.completion",
            "created": 1,
            "model": payload["model"],
            "choices": [
                {
                    "index": 0,
                    "message": message,
                    "finish_reason": "tool_calls" if functions else "stop",
                }
            ],
            "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
        }


def eventually(probe, timeout=28):
    stop = monotonic() + timeout
    while monotonic() < stop:
        value = probe()
        if value:
            return value
        sleep(0.12)
    raise AssertionError("condition did not become true")


class Worker:
    def __init__(self, url, logfile):
        self.url = url
        self.logfile = logfile
        self.process = None

    def start(self):
        with self.logfile.open("ab") as log:
            offset = log.tell()
            self.process = subprocess.Popen(
                [sys.executable, "-B", "-c", _WORKER, self.url], stdout=log, stderr=log
            )

        def ready():
            current = self.logfile.read_bytes()[offset:].decode(
                "utf-8", errors="replace"
            )
            assert self.process.poll() is None, current
            return "DBOS worker ready" in current

        eventually(ready)

    def kill(self):
        if self.process is not None and self.process.poll() is None:
            self.process.kill()
            self.process.wait(timeout=10)


@pytest.fixture
def system(monkeypatch, tmp_path):
    original = make_url(os.environ["POR_TEST_DATABASE_URL"])
    name = "por_p2_test_" + uuid4().hex[:12]
    admin = create_engine(original, isolation_level="AUTOCOMMIT")
    with admin.connect() as connection:
        connection.execute(text(f'CREATE DATABASE "{name}"'))
    url = original.set(database=name).render_as_string(hide_password=False)
    monkeypatch.setenv("POR_DATABASE_URL", url)
    monkeypatch.setenv("POR_PROVIDER", "deepseek")
    monkeypatch.delenv("POR_MODEL", raising=False)
    monkeypatch.delenv("POR_TOKEN_LIMIT", raising=False)
    monkeypatch.setenv(
        "POR_API_TOKENS",
        json.dumps(
            {"alice": "local-alice-test-token", "bob": "local-bobby-test-token"}
        ),
    )
    provider = ReplayProvider()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            result = json.dumps(provider.reply(payload), ensure_ascii=False).encode()
            try:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(result)))
                self.end_headers()
                self.wfile.write(result)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    serving = Thread(target=server.serve_forever, daemon=True)
    serving.start()
    worker = Worker(f"http://127.0.0.1:{server.server_port}", tmp_path / "worker.log")
    try:
        worker.start()
        with TestClient(app) as http:
            yield http, provider, worker
    finally:
        worker.kill()
        if provider.gate:
            provider.gate.release.set()
        server.shutdown()
        server.server_close()
        serving.join(timeout=5)
        runs.engine().dispose()
        with admin.connect() as connection:
            connection.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
        admin.dispose()


def submit(http, key, focus=None, headers=ALICE):
    response = http.post(
        "/runs", headers={**headers, "Idempotency-Key": key}, json={"focus": focus}
    )
    assert response.status_code == 202, response.text
    assert response.headers["location"] == f"/runs/{response.json()['id']}"
    return response.json()


def read(http, run_id):
    response = http.get(f"/runs/{run_id}", headers=ALICE)
    assert response.status_code == 200, response.text
    return response.json()


def wait_for(http, run_id, status):
    def probe():
        record = read(http, run_id)
        if record["status"] == status:
            return record
        assert record["status"] not in runs.TERMINAL, record
        return None

    return eventually(probe)


def decide(http, run_id, version, decision="approve", **kwargs):
    return http.post(
        f"/runs/{run_id}/approval",
        headers=ALICE,
        json={"version": version, "decision": decision, **kwargs},
    )


def test_async_idempotency_owner_clarification_and_versioned_approval(
    system, monkeypatch
):
    http, provider, _ = system
    gate = provider.block("plan")
    record = submit(http, "same-key", "澄清合同")
    run_id = record["id"]
    assert gate.entered.wait(12)
    assert read(http, run_id)["status"] == "planning"
    monkeypatch.setenv("POR_MODEL", "updated-after-submission")
    repeated = submit(http, "same-key", "澄清合同")
    assert (
        repeated["id"] == run_id
        and repeated["configuration"]["model"] == "deepseek-flash"
    )
    assert (
        http.post(
            "/runs", headers={**ALICE, "Idempotency-Key": "same-key"}, json={}
        ).status_code
        == 409
    )
    assert http.get(f"/runs/{run_id}", headers=BOB).status_code == 404
    assert http.post(f"/runs/{run_id}/cancel", headers=BOB).status_code == 404
    gate.release.set()

    pending = wait_for(http, run_id, "awaiting_clarification")["pending"]
    response = http.post(
        f"/runs/{run_id}/clarification",
        headers=ALICE,
        json={"version": pending["version"], "answers": {"wrong": "知情权"}},
    )
    assert response.status_code == 409
    response = http.post(
        f"/runs/{run_id}/clarification",
        headers=ALICE,
        json={"version": pending["version"], "answers": {"scope": "知情权"}},
    )
    assert response.status_code == 202
    old = wait_for(http, run_id, "awaiting_approval")["pending"]
    assert (
        decide(
            http, run_id, old["version"], "edit", brief_md="# 编辑后\n核对公开回应"
        ).status_code
        == 202
    )
    pending = eventually(
        lambda: (
            item
            if (item := read(http, run_id)["pending"])
            and item["version"] > old["version"]
            else None
        )
    )
    assert pending["expires_at"] == old["expires_at"]
    assert decide(http, run_id, old["version"]).status_code == 409
    assert decide(http, run_id, pending["version"]).status_code == 202
    finished = wait_for(http, run_id, "completed")
    assert finished["brief"]["markdown"].startswith("# 编辑后")
    assert (
        len(finished["research"]["evidence"]) == 7
        and finished["case_version"] == "xibei-2025-09.v1"
    )
    assert finished["report"]["citations"] == ["WEB-01", "KB-01"]
    assert (
        finished["usage"]["complete"] is True
        and finished["usage"]["total_tokens"] == 180
    )
    assert set(provider.models) == {"deepseek-flash"}
    report = http.get(f"/runs/{run_id}/report", headers=ALICE)
    assert report.status_code == 200 and report.text == finished["report"]["markdown"]
    assert http.get(f"/runs/{run_id}/report", headers=BOB).status_code == 404
    response = http.post(f"/runs/{run_id}/cancel", headers=ALICE)
    assert (
        response.json()["status"] == "completed"
        and response.json()["cancel_requested"] is False
    )


def test_abrupt_worker_restart_replays_committed_specialist_and_research(
    system, tmp_path
):
    http, provider, worker = system
    first = provider.block("knowledge_final")
    run_id = submit(http, "recover")["id"]
    approval = wait_for(http, run_id, "awaiting_approval")["pending"]
    restart = monotonic()
    worker.kill()
    assert decide(http, run_id, approval["version"]).status_code == 202
    worker.start()
    assert first.entered.wait(15)
    after_approval_ms = round((monotonic() - restart) * 1000)
    eventually(
        lambda: any(
            step["function_name"] == "por.specialist" and step.get("error") is None
            for step in runs.client().list_workflow_steps(run_id)
        )
    )
    worker.kill()
    first.release.set()

    second = provider.block("report")
    restart = monotonic()
    worker.start()
    assert second.entered.wait(18)
    after_specialist_ms = round((monotonic() - restart) * 1000)
    committed = read(http, run_id)["research"]
    assert len(committed["evidence"]) == 7
    assert provider.calls["plan"] == provider.calls["manager_dispatch"] == 1
    assert provider.calls["public_lookup"] == provider.calls["public_final"] == 1
    assert provider.calls["knowledge_lookup"] == provider.calls["knowledge_final"] == 2
    worker.kill()
    second.release.set()

    restart = monotonic()
    worker.start()
    finished = wait_for(http, run_id, "completed")
    assert finished["research"] == committed and provider.calls["manager_final"] == 1
    assert provider.calls["report"] == 2 and provider.calls["public_final"] == 1
    assert finished["usage"]["calls_started"] == sum(provider.calls.values()) == 11
    assert (
        finished["usage"]["calls_returned"] == 9
        and finished["usage"]["total_tokens"] == 180
    )
    assert finished["usage"]["complete"] is False
    (tmp_path / "recovery.json").write_text(
        json.dumps(
            {
                "run_id": run_id,
                "status": finished["status"],
                "restart_after_approval_wait_to_research_ms": after_approval_ms,
                "restart_after_specialist_to_report_ms": after_specialist_ms,
                "restart_during_report_to_delivery_ms": round(
                    (monotonic() - restart) * 1000
                ),
                "provider_calls": dict(provider.calls),
                "usage": finished["usage"],
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )


def test_cancellation_fences_new_work_and_wins_before_report_commit(system):
    http, provider, _ = system
    gate = provider.block("report")
    run_id = submit(http, "cancel-report")["id"]
    approval = wait_for(http, run_id, "awaiting_approval")["pending"]
    assert decide(http, run_id, approval["version"]).status_code == 202
    assert gate.entered.wait(15)
    response = http.post(f"/runs/{run_id}/cancel", headers=ALICE)
    assert (
        response.status_code == 202 and response.json()["status"] == "cancel_requested"
    )
    gate.release.set()
    finished = wait_for(http, run_id, "cancelled")
    assert finished["report"] is None and finished["research"] is not None
    assert (
        finished["usage"]["calls_started"] == finished["usage"]["calls_returned"] == 8
    )
    assert http.get(f"/runs/{run_id}/report", headers=ALICE).status_code == 409

    waiting = submit(http, "cancel-wait")["id"]
    wait_for(http, waiting, "awaiting_approval")
    assert http.post(f"/runs/{waiting}/cancel", headers=ALICE).status_code == 202
    cancelled = wait_for(http, waiting, "cancelled")
    assert cancelled["usage"]["calls_started"] == 1 and cancelled["research"] is None

    dispatch = provider.block("manager_dispatch")
    researching = submit(http, "cancel-during-model")["id"]
    approval = wait_for(http, researching, "awaiting_approval")["pending"]
    assert decide(http, researching, approval["version"]).status_code == 202
    assert dispatch.entered.wait(15)
    assert (
        http.post(f"/runs/{researching}/cancel", headers=ALICE).json()["status"]
        == "cancel_requested"
    )
    dispatch.release.set()
    stopped = wait_for(http, researching, "cancelled")
    assert stopped["usage"]["calls_started"] == stopped["usage"]["calls_returned"] == 2
