"""Focused PostgreSQL contracts exercised through HTTP commands and real worker processes."""

import base64
import json
import os
import socket
import subprocess
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from threading import Event, Lock, Thread
from time import monotonic, sleep
from uuid import uuid4

import httpx
import pytest
import uvicorn
from dbos import error as dbos_error
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from por import retry as retry_module
from por import runs
from por.api import app

pytestmark = pytest.mark.skipif(
    not os.environ.get("POR_TEST_DATABASE_URL"),
    reason="requires a PostgreSQL test server",
)
ALICE = {"Authorization": "Bearer local-alice-test-token"}
BOB = {"Authorization": "Bearer local-bobby-test-token"}
_WORKER = """
import os, sys
from pathlib import Path
from time import sleep
from openai import AsyncOpenAI
from por import runs, runtime
from por.data_platform.evidence import load_case
from por.workflow import run_worker
runtime.model_client = lambda settings: AsyncOpenAI(
    base_url=sys.argv[1], api_key='local-fixture-token', timeout=30, max_retries=0,
)
if os.environ.get('POR_TEST_LONG_REPLAY') == 'yes':
    def long_case(case_id):
        case = load_case(case_id)
        first, *rest = case.evidence
        long = first.model_copy(update={'text': first.text + '｜测试长文｜' * 320 + 'PAGE-TAIL-VERIFIED'})
        return case.model_copy(update={'evidence': (long, *rest)})
    runtime.load_case = long_case
barriers = Path(os.environ['POR_TEST_CHECKPOINT_DIR'])
def pause(name):
    flag, entered = barriers / f'pause-{name}', barriers / f'entered-{name}'
    if flag.exists() and not entered.exists():
        entered.touch()
        while flag.exists():
            sleep(0.05)
store_image_context = runs.store_image_context
open_interaction = runs.open_interaction
def gated_image(*args):
    pause('image')
    return store_image_context(*args)
def gated_approval(db, run_id, kind, values, *args):
    if values.get('updated_by') == 'ai':
        pause('revision')
    return open_interaction(db, run_id, kind, values, *args)
runs.store_image_context = gated_image
runs.open_interaction = gated_approval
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
        self.long = False
        self.pages = []
        self.report_inputs = []
        self.omit_usage = None
        self.truncate_report = False
        self.fail_component = None
        self.image_requests = []
        self.plan_questions = []
        self.revision_inputs = []
        self.l2 = False
        self.compact_manager = True
        self.compact_specialist = True
        self.summary_requests = []
        self.compacted_manager_inputs = []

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
            self.plan_questions.append(prompt["question"])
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
        elif "压缩成结构化研究摘要" in system:
            component = "research_summary"
            content = self.summary_reply(payload)
        elif "根据反馈修改企业舆情研究 Brief" in system:
            component = "brief_revision"
            revision = json.loads(payload["messages"][-1]["content"])
            self.revision_inputs.append(revision)
            content = json.dumps(
                {
                    "brief_md": revision["current_brief"]
                    + "\n- AI 修订："
                    + revision["feedback"]
                },
                ensure_ascii=False,
            )
        elif "识别用户提供的图片" in system:
            component = "vision"
            material = payload["messages"][-1]["content"]
            self.image_requests.append(
                [
                    entry["image_url"]["url"]
                    for entry in material
                    if entry["type"] == "image_url"
                ]
            )
            content = (
                "图片识别测试标记 STAGE035。用户上传的合成截图，日期为 2025-09-17。"
            )
        elif "你负责企业突发舆情研究" in system:
            component = "manager_final" if has_tool else "manager_dispatch"
            if self.l2 and self.compact_manager:
                component, content, functions = self.l2_manager(payload, names)
            elif self.long:
                component, content, functions = self.long_manager(payload, names)
            elif has_tool:
                assert {"research_public_web", "research_knowledge_base"} <= names
                assert "read_research" not in names
                content = "公开材料 [WEB-01]，合成响应依据 [KB-01]。"
            else:
                assert names == {"research_public_web", "research_knowledge_base"}
                functions = [
                    ("research_public_web", {"input": "核对公开事件"}),
                    ("research_knowledge_base", {"input": "取合成规程"}),
                ]
        elif "你负责网络检索" in system:
            component = "public_final" if has_tool else "public_lookup"
            if self.l2 and self.compact_specialist:
                component, content, functions = self.l2_public(payload, names)
            elif self.long:
                component, content, functions = self.long_public(payload, names)
            elif has_tool:
                assert "search_public_evidence" in names
                content = "公开材料记载了争议起点。[WEB-01]"
            else:
                assert "search_public_evidence" in names and names <= {
                    "search_public_evidence",
                    "read_evidence",
                }
                functions = [("search_public_evidence", {"topic": "all"})]
        elif "你负责知识库检索" in system:
            component = "knowledge_final" if has_tool else "knowledge_lookup"
            if has_tool:
                assert "search_knowledge_evidence" in names
                if self.long:
                    self.pages.append(tool_outputs(payload, "read_evidence")[0])
                content = "合成企业内部资料供演练。[KB-01]"
            else:
                assert "search_knowledge_evidence" in names and names <= {
                    "search_knowledge_evidence",
                    "read_evidence",
                }
                functions = [("search_knowledge_evidence", {"topic": "all"})]
                if self.long:
                    assert "read_evidence" in names
                    assert "PUBLIC-PRIVATE-SESSION" not in json.dumps(
                        payload["messages"]
                    )
                    functions.append(
                        ("read_evidence", {"ref": "WEB-01", "offset": 80, "limit": 64})
                    )
        else:
            component = "report"
            assert not names and "证据记录" in payload["messages"][-1]["content"]
            if self.long:
                request = payload["messages"][-1]["content"]
                findings, raw_evidence = request.rsplit("\n证据记录\n", 1)
                self.report_inputs.append(
                    (
                        json.loads(raw_evidence),
                        json.loads(findings.rsplit("\n专业成果\n", 1)[1]),
                    )
                )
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
        if component == self.fail_component:
            return {
                "_status": 502,
                "error": {
                    "message": "fixture provider failure",
                    "type": "server_error",
                },
            }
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
        finish = "tool_calls" if functions else "stop"
        if component == "report" and self.truncate_report:
            finish = "length"
        response = {
            "id": f"chatcmpl-{number}",
            "object": "chat.completion",
            "created": 1,
            "model": payload["model"],
            "choices": [
                {
                    "index": 0,
                    "message": message,
                    "finish_reason": finish,
                }
            ],
            "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
        }
        if component == self.omit_usage:
            del response["usage"]
        return response

    def summary_reply(self, payload):
        body = json.loads(payload["messages"][-1]["content"])
        self.summary_requests.append(body)
        available = body["available_evidence_ids"]
        ref = next((item for item in available if item.startswith("WEB-")), None)
        finding = {
            "statement": "公开材料记录了争议起点。",
            "evidence_ids": [ref] if ref else [],
            "research_ids": [],
            "conditions": "冻结样本时间窗内",
        }
        return json.dumps(
            {
                "findings": [finding],
                "completed_tasks": [
                    {"task": "早期检索", "outcome": "已取得预览", "evidence_ids": [ref] if ref else []}
                ],
                "evidence_gaps": [{"gap": "监管回应原文", "needed": "回查 WEB-04"}],
                "conflicts": [],
                "pending_tasks": [{"task": "核对日期缺口"}],
            },
            ensure_ascii=False,
        )

    def l2_manager(self, payload, names):
        messages = json.dumps(payload["messages"], ensure_ascii=False)
        if "已压缩历史的研究摘要" in messages:
            self.compacted_manager_inputs.append(payload["messages"])
            return "manager_compacted_final", "公开事实 [WEB-01] 和合成规程 [KB-01]。", []
        if not tool_outputs(payload, "research_public_web"):
            assert {"research_public_web", "research_knowledge_base"} <= names
            return (
                "manager_dispatch",
                None,
                [
                    ("research_public_web", {"input": "核对公开事件"}),
                    ("research_knowledge_base", {"input": "取合成规程"}),
                ],
            )
        if not tool_outputs(payload, "read_evidence"):
            assert "read_evidence" in names
            return (
                "manager_page",
                None,
                [("read_evidence", {"ref": "WEB-01", "offset": 0, "limit": 64})],
            )
        raise AssertionError("the Manager did not receive a compacted input")

    def l2_public(self, payload, names):
        if "已压缩历史的研究摘要" in json.dumps(payload["messages"], ensure_ascii=False):
            assert called_tools(payload["messages"]) == ["read_evidence"]
            return "l2_public_final", "公开材料核对完成。[WEB-01]", []
        if not tool_outputs(payload, "search_public_evidence"):
            assert "search_public_evidence" in names
            return "l2_public_lookup", None, [("search_public_evidence", {"topic": "all"})]
        if not tool_outputs(payload, "read_evidence"):
            assert "read_evidence" in names
            return (
                "l2_public_page",
                None,
                [("read_evidence", {"ref": "WEB-01", "offset": 80, "limit": 64})],
            )
        raise AssertionError("the specialist did not receive a compacted input")

    def long_manager(self, payload, names):
        public = tool_outputs(payload, "research_public_web")
        knowledge = tool_outputs(payload, "research_knowledge_base")
        assert {"research_public_web", "research_knowledge_base"} <= names
        assert payload.get("tool_choice") != "none"
        if not public:
            assert names == {"research_public_web", "research_knowledge_base"}
            return (
                "manager_dispatch",
                None,
                [("research_public_web", {"input": "核对长公开证据"})],
            )
        if not knowledge:
            assert public[0]["next_offset"] == 400
            assert "FULL-SPECIALIST-TAIL" not in public[0]["text"]
            return (
                "manager_knowledge",
                None,
                [("research_knowledge_base", {"input": "独立核对规程，可回查 WEB-01"})],
            )
        memory = tool_outputs(payload, "read_research")
        if not memory:
            assert "read_research" in names
            return (
                "manager_memory",
                None,
                [
                    (
                        "read_research",
                        {
                            "ref": public[0]["research_id"],
                            "offset": public[0]["total_chars"] - 64,
                            "limit": 64,
                        },
                    )
                ],
            )
        assert "FULL-SPECIALIST-TAIL" in memory[0]["text"]
        if len(public) == 1:
            return (
                "manager_followup",
                None,
                [("research_public_web", {"input": "复核日期缺口，查看 WEB-04。"})],
            )
        assert public[1]["research_id"] != public[0]["research_id"]
        return "manager_final", "公开事实 [WEB-01] 和合成规程 [KB-01]。", []

    def long_public(self, payload, names):
        lookups = tool_outputs(payload, "search_public_evidence")
        if "复核日期缺口" in json.dumps(payload["messages"], ensure_ascii=False):
            assert "PUBLIC-PRIVATE-SESSION" not in json.dumps(payload["messages"])
            if not lookups:
                assert "search_public_evidence" in names
                return (
                    "followup_lookup",
                    None,
                    [("search_public_evidence", {"topic": "timeline"})],
                )
            assert any(record["id"] == "WEB-04" for record in lookups[0])
            return "followup_final", "复核时间线，监管部门进展参见 [WEB-04]。", []
        if not lookups:
            assert "search_public_evidence" in names
            return "public_lookup", None, [("search_public_evidence", {"topic": "all"})]
        first = next(record for record in lookups[0] if record["id"] == "WEB-01")
        assert len(first["text"]) == first["next_offset"] == 80
        assert first["total_chars"] > 1000
        pages = tool_outputs(payload, "read_evidence")
        assert "read_evidence" in names
        if not pages:
            return (
                "public_page",
                None,
                [("read_evidence", {"ref": "WEB-01", "offset": 80, "limit": 64})],
            )
        if len(pages) == 1:
            assert len(pages[0]["text"]) == 64 and pages[0]["next_offset"] == 144
            return (
                "public_tail",
                None,
                [
                    (
                        "read_evidence",
                        {
                            "ref": "WEB-01",
                            "offset": first["total_chars"] - 64,
                            "limit": 64,
                        },
                    )
                ],
            )
        assert pages[-1]["text"].endswith("PAGE-TAIL-VERIFIED")
        return (
            "public_final",
            "PUBLIC-PRIVATE-SESSION "
            + "公开材料核对。" * 120
            + " FULL-SPECIALIST-TAIL [WEB-01]",
            [],
        )


def tool_outputs(payload, name):
    identifiers = {
        call["id"]
        for message in payload["messages"]
        for call in message.get("tool_calls", [])
        if call["function"]["name"] == name
    }
    return [
        json.loads(message["content"])
        for message in payload["messages"]
        if message["role"] == "tool" and message["tool_call_id"] in identifiers
    ]


def called_tools(messages):
    return [
        call["function"]["name"]
        for message in messages
        for call in message.get("tool_calls", [])
    ]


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
def system(monkeypatch, tmp_path, request):
    options = getattr(request, "param", False)
    if not isinstance(options, dict):
        options = {"long": bool(options)}
    long_case = bool(options.get("long") or options.get("long_case"))
    original = make_url(os.environ["POR_TEST_DATABASE_URL"])
    name = "por_p2_test_" + uuid4().hex[:12]
    admin = create_engine(original, isolation_level="AUTOCOMMIT")
    with admin.connect() as connection:
        connection.execute(text(f'CREATE DATABASE "{name}"'))
    url = original.set(database=name).render_as_string(hide_password=False)
    monkeypatch.setenv("POR_DATABASE_URL", url)
    monkeypatch.setenv("POR_TEST_CHECKPOINT_DIR", str(tmp_path))
    monkeypatch.setenv("POR_PROVIDER", "deepseek")
    monkeypatch.delenv("POR_MODEL", raising=False)
    monkeypatch.delenv("POR_TOKEN_LIMIT", raising=False)
    monkeypatch.setenv("POR_TEST_LONG_REPLAY", "yes" if long_case else "no")
    monkeypatch.setenv("POR_ENABLE_TAVILY", "false")
    monkeypatch.setenv("POR_MCP_PLUGINS", "")
    monkeypatch.setenv("POR_L1_ENABLED", "true")
    monkeypatch.setenv(
        "POR_EVIDENCE_PREVIEW_CHARS", "80" if long_case else "360"
    )
    monkeypatch.setenv("POR_RESEARCH_PREVIEW_CHARS", "400" if long_case else "900")
    if "l2_trigger_tokens" in options:
        monkeypatch.setenv("POR_L2_TRIGGER_TOKENS", str(options["l2_trigger_tokens"]))
    if "l2_keep_recent_turns" in options:
        monkeypatch.setenv(
            "POR_L2_KEEP_RECENT_TURNS", str(options["l2_keep_recent_turns"])
        )
    monkeypatch.setenv(
        "POR_API_TOKENS",
        json.dumps(
            {"alice": "local-alice-test-token", "bob": "local-bobby-test-token"}
        ),
    )
    provider = ReplayProvider()
    provider.long = bool(options.get("long"))
    provider.l2 = bool(options.get("l2"))
    provider.compact_manager = bool(options.get("compact_manager", True))
    provider.compact_specialist = bool(options.get("compact_specialist", True))

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            received = provider.reply(payload)
            status = received.pop("_status", 200)
            result = json.dumps(received, ensure_ascii=False).encode()
            try:
                self.send_response(status)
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


def retry(http, run_id, key, owner=ALICE):
    return http.post(f"/runs/{run_id}/retry", headers={**owner, "Idempotency-Key": key})


def native_terminal(http, run_id):
    def probe():
        record = read(http, run_id)
        return record if record["native_status"] in runs.NATIVE_TERMINAL else None

    return eventually(probe)


def event_frames(lines):
    frame = {}
    for line in lines:
        if not line:
            if frame:
                yield frame
                frame = {}
        elif line.startswith("id: "):
            frame["id"] = int(line[4:])
        elif line.startswith("event: "):
            frame["name"] = line[7:]
        elif line.startswith("data: "):
            frame["data"] = json.loads(line[6:])


@pytest.fixture
def live_http():
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    config = uvicorn.Config(
        app, lifespan="off", ws="none", log_level="error", access_log=False
    )
    server = uvicorn.Server(config)
    serving = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    serving.start()
    try:
        eventually(lambda: server.started)
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=12) as client:
            yield client
    finally:
        server.should_exit = True
        serving.join(timeout=8)
        listener.close()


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
    native_terminal(http, run_id)
    assert retry(http, run_id, "p35-retry-delivery").status_code == 202
    delivered = wait_for(http, run_id, "completed")
    assert delivered["generation"] == 1 and delivered["usage"]["calls_started"] == 8
    assert provider.calls["report"] == 1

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


@pytest.mark.parametrize("system", [True], indirect=True)
def test_phase03_long_evidence_and_isolated_specialists_survive_recovery(
    system, tmp_path
):
    http, provider, worker = system
    gate = provider.block("knowledge_final")
    run_id = submit(http, "p3-l1-recovery")["id"]
    approval = wait_for(http, run_id, "awaiting_approval")["pending"]
    assert decide(http, run_id, approval["version"]).status_code == 202
    assert gate.entered.wait(16)
    before = read(http, run_id)
    assert before["usage"]["models_in_flight"] == 1
    assert before["usage"]["tools_in_flight"] == 0
    worker.kill()
    gate.release.set()
    report = provider.block("report")
    worker.start()
    assert report.entered.wait(16)
    committed_research = read(http, run_id)["research"]
    worker.kill()
    report.release.set()
    worker.start()
    finished = wait_for(http, run_id, "completed")
    assert finished["research"] == committed_research
    sources = {item["id"]: item for item in finished["research"]["evidence"]}
    assert sources["WEB-01"]["text"].endswith("PAGE-TAIL-VERIFIED")
    assert len(sources) == 7 and finished["report"]["citations"] == ["WEB-01", "KB-01"]
    assert provider.pages[0] == provider.pages[1]
    assert provider.pages[0]["text"] == sources["WEB-01"]["text"][80:144]
    assert provider.calls["public_lookup"] == provider.calls["public_final"] == 1
    assert provider.calls["knowledge_lookup"] == provider.calls["knowledge_final"] == 2
    assert provider.calls["followup_lookup"] == provider.calls["followup_final"] == 1
    assert provider.calls["report"] == 2
    usage = finished["usage"]
    assert usage["calls_started"] == sum(provider.calls.values())
    assert usage["calls_returned"] + 2 == usage["calls_started"]
    assert usage["models_unconfirmed"] == 2 and usage["models_in_flight"] == 0
    assert usage["tool_calls"] == usage["search_calls"] == 4
    selected = {
        row["id"]: row
        for row in finished["agent_calls"]
        if row["id"] in finished["research"]["specialist_ids"]
    }
    assert Counter(row["role"] for row in selected.values()) == {
        "public_web": 2,
        "knowledge_base": 1,
    }
    assert len({row["sdk_call_id"] for row in selected.values()}) == 3
    public = [row for row in selected.values() if row["role"] == "public_web"]
    knowledge = next(
        row for row in selected.values() if row["role"] == "knowledge_base"
    )
    assert any("FULL-SPECIALIST-TAIL" in row["result"] for row in public)
    assert any(row["result"].startswith("复核时间线") for row in public)
    assert "PUBLIC-PRIVATE-SESSION" not in knowledge["result"]
    assert "WEB-01" in knowledge["evidence_ids"]
    expected_evidence = [
        {key: value for key, value in record.items() if value is not None}
        for record in finished["research"]["evidence"]
    ]
    expected_specialists = [
        {"role": selected[ref]["role"], "result": selected[ref]["result"]}
        for ref in finished["research"]["specialist_ids"]
    ]
    assert provider.report_inputs == [(expected_evidence, expected_specialists)] * 2
    manager = next(
        row
        for row in finished["agent_calls"]
        if row["role"] == "manager" and row["status"] == "completed"
    )
    assert "read_research" in {call["name"] for call in manager["tools"]}
    assert any(
        row["status"] == "unconfirmed" and row["role"] == "knowledge_base"
        for row in finished["agent_calls"]
    )
    (tmp_path / "l1-recovery.json").write_text(
        json.dumps(
            {
                "run_id": run_id,
                "status": finished["status"],
                "stored_chars": len(sources["WEB-01"]["text"]),
                "preview_chars": 80,
                "evidence_ids": sorted(sources),
                "citations": finished["report"]["citations"],
                "provider_calls": dict(provider.calls),
                "usage": {
                    key: value
                    for key, value in usage.items()
                    if key not in {"receipts", "tool_receipts"}
                },
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )


def test_phase03_atomic_call_limits_under_concurrent_admission(system, monkeypatch):
    http, provider, _ = system
    for env, value in (
        ("POR_MAX_MODEL_CALLS", "2"),
        ("POR_MAX_TOOL_CALLS", "2"),
        ("POR_MAX_SEARCH_CALLS", "1"),
    ):
        monkeypatch.setenv(env, value)
    gate = provider.block("plan")
    run_id = submit(http, "p3-atomic-budget")["id"]
    assert gate.entered.wait(15)
    invocation_id = str(uuid4())

    def race(candidate):
        try:
            return "admitted", candidate()
        except runs.CallLimitReached as exc:
            return "rejected", str(exc)

    def model(_index):
        return race(lambda: runs.admit_model(run_id, "fake-contender", None))

    def search(index):
        return race(
            lambda: runs.admit_tool(
                run_id, invocation_id, str(index), "fake-search", True
            )
        )

    try:
        with ThreadPoolExecutor(max_workers=6) as pool:
            model_results = list(pool.map(model, range(6)))
            search_results = list(pool.map(search, range(6)))
        assert [status for status, _ in model_results].count("admitted") == 1
        assert {reason for status, reason in model_results if status == "rejected"} == {
            "model_calls"
        }
        assert [status for status, _ in search_results].count("admitted") == 1
        assert {
            reason for status, reason in search_results if status == "rejected"
        } == {"search_calls"}
        runs.admit_tool(run_id, invocation_id, "plain", "fake-fetch", False)
        with pytest.raises(runs.CallLimitReached, match="tool_calls"):
            runs.admit_tool(run_id, invocation_id, "extra", "fake-fetch", False)
        admitted = read(http, run_id)["usage"]
        assert admitted["models_in_flight"] == admitted["tools_in_flight"] == 2
        assert admitted["tool_calls"] == 2 and admitted["search_calls"] == 1
        assert http.post(f"/runs/{run_id}/cancel", headers=ALICE).status_code == 202
    finally:
        gate.release.set()
    cancelled = wait_for(http, run_id, "cancelled")["usage"]
    assert cancelled["models_in_flight"] == cancelled["tools_in_flight"] == 0
    assert cancelled["models_unconfirmed"] == 1 and cancelled["tools_unconfirmed"] == 2


def test_phase03_token_threshold_missing_usage_and_truncated_report(
    system, monkeypatch
):
    http, provider, _ = system
    monkeypatch.setenv("POR_TOKEN_LIMIT", "20")
    run_id = submit(http, "p3-settled-threshold")["id"]
    approval = wait_for(http, run_id, "awaiting_approval")["pending"]
    assert decide(http, run_id, approval["version"]).status_code == 202
    denied = wait_for(http, run_id, "failed")
    assert denied["error"]["kind"] == "TokenLimitReached"
    assert (
        denied["usage"]["calls_started"] == 1 and denied["usage"]["total_tokens"] == 20
    )
    assert denied["usage"]["tool_calls"] == 0

    monkeypatch.delenv("POR_TOKEN_LIMIT")
    provider.omit_usage = "plan"
    provider.truncate_report = True
    run_id = submit(http, "p3-truncation")["id"]
    approval = wait_for(http, run_id, "awaiting_approval")["pending"]
    assert decide(http, run_id, approval["version"]).status_code == 202
    failed = wait_for(http, run_id, "failed")
    assert failed["error"]["kind"] == "InvalidReport"
    assert failed["report"] is None and failed["research"] is not None
    assert failed["usage"]["calls_started"] == failed["usage"]["calls_returned"] == 8
    assert (
        failed["usage"]["models_unconfirmed"] == 1
        and failed["usage"]["complete"] is False
    )
    assert failed["usage"]["total_tokens"] == 140


def test_phase035_vision_and_ai_brief_checkpoints_survive_worker_loss(system, tmp_path):
    http, provider, worker = system
    (tmp_path / "pause-image").touch()
    (tmp_path / "pause-revision").touch()
    data = BytesIO()
    Image.new("RGB", (20, 16), "white").save(data, "PNG")
    content = data.getvalue()
    image = {
        "name": "test.png",
        "media_type": "image/png",
        "data": base64.b64encode(content).decode(),
    }
    response = http.post(
        "/runs",
        headers={**ALICE, "Idempotency-Key": "p35-image"},
        json={"images": [image, image]},
    )
    assert response.status_code == 202, response.text
    run_id = response.json()["id"]
    assert "data" not in response.json()["request"]["images"][0]
    assert http.get(f"/runs/{run_id}/images/1", headers=ALICE).content == content
    assert http.get(f"/runs/{run_id}/images/1", headers=BOB).status_code == 404
    eventually(lambda: (tmp_path / "entered-image").exists())
    assert any(
        step["function_name"] == "por.understand_images" and not step.get("error")
        for step in runs.client().list_workflow_steps(run_id)
    )
    worker.kill()
    worker.start()
    initial = wait_for(http, run_id, "awaiting_approval")["pending"]
    assert provider.calls["vision"] == 1 and "STAGE035" in provider.plan_questions[0]
    assert len(provider.image_requests[0]) == 2 and provider.image_requests[0][
        0
    ].startswith("data:image/png;base64,")

    assert (
        decide(
            http, run_id, initial["version"], "revise", feedback="核对截图日期"
        ).status_code
        == 202
    )
    eventually(lambda: (tmp_path / "entered-revision").exists())
    assert any(
        step["function_name"] == "por.revise_brief" and not step.get("error")
        for step in runs.client().list_workflow_steps(run_id)
    )
    worker.kill()
    worker.start()
    pending = wait_for(http, run_id, "awaiting_approval")["pending"]
    assert (
        pending["version"] > initial["version"]
        and pending["expires_at"] == initial["expires_at"]
    )
    assert "AI 修订：核对截图日期" in pending["brief_md"]
    assert (
        "STAGE035" in provider.revision_inputs[0]["question"]
        and provider.calls["brief_revision"] == 1
    )
    assert decide(http, run_id, initial["version"]).status_code == 409
    for index in range(2):
        version = pending["version"]
        assert (
            decide(
                http, run_id, version, "revise", feedback=f"补充范围 {index}"
            ).status_code
            == 202
        )
        pending = eventually(
            lambda: (
                item
                if (item := read(http, run_id)["pending"]) and item["version"] > version
                else None
            )
        )
    assert pending["ai_edits_remaining"] == 0
    assert (
        decide(
            http, run_id, pending["version"], "revise", feedback="第四次修改"
        ).status_code
        == 409
    )
    assert decide(http, run_id, pending["version"]).status_code == 202
    result = wait_for(http, run_id, "completed")
    assert (
        provider.calls["vision"] == 1
        and provider.calls["plan"] == 1
        and provider.calls["brief_revision"] == 3
    )
    assert (
        result["brief"]["version"] == pending["version"]
        and "STAGE035" in result["image_context"]
    )


def test_phase035_sse_disconnect_cancelled_wait_and_retry(system, live_http):
    http, provider, _ = system
    run_id = submit(http, "p35-stream")["id"]
    endpoint = f"/runs/{run_id}"
    old = wait_for(http, run_id, "awaiting_approval")["pending"]
    assert live_http.get(endpoint + "/events", headers=BOB).status_code == 404
    with live_http.stream("GET", endpoint + "/events", headers=ALICE) as stream:
        assert stream.status_code == 200 and stream.headers["content-type"].startswith(
            "text/event-stream"
        )
        first = next(event_frames(stream.iter_lines()))
        assert first["name"] == "run_queued"
    # Disconnecting only the reader leaves the same pending approval alive.
    assert read(http, run_id)["pending"]["version"] == old["version"]
    for _ in range(2):
        assert http.post(endpoint + "/cancel", headers=ALICE).status_code == 202
    assert wait_for(http, run_id, "cancelled")["usage"]["calls_started"] == 1
    native_terminal(http, run_id)
    original = list(
        event_frames(http.get(endpoint + "/events", headers=ALICE).text.splitlines())
    )
    assert sum(event["name"] == "cancel_requested" for event in original) == 1
    assert (
        original[-1]["name"] == "run_terminal"
        and original[-1]["data"]["status"] == "cancelled"
    )
    assert retry(http, run_id, "foreign", BOB).status_code == 404
    assert retry(http, run_id, "retry-wait").status_code == 202
    current = wait_for(http, run_id, "awaiting_approval")["pending"]
    assert current["version"] > old["version"] and current["generation"] == 1
    assert decide(http, run_id, old["version"]).status_code == 409
    # Resume from before the old terminal. The stream must keep reading the new attempt.
    with live_http.stream(
        "GET",
        endpoint + "/events",
        headers={**ALICE, "Last-Event-ID": str(original[-2]["id"])},
    ) as stream:
        parser = event_frames(stream.iter_lines())
        replayed = next(parser)
        assert replayed == original[-1]
        requested = next(parser)
        assert (
            requested["name"] == "retry_requested"
            and requested["data"]["next_generation"] == 1
        )
        restarted = next(parser)
        assert (
            restarted["name"] == "retry_started"
            and restarted["data"]["generation"] == 1
        )
        assert decide(http, run_id, current["version"]).status_code == 202
        remaining = list(parser)
    assert (
        remaining[-1]["name"] == "run_terminal"
        and remaining[-1]["data"]["status"] == "completed"
    )
    assert remaining[-1]["data"]["generation"] == 1
    assert provider.calls["plan"] == 1
    assert retry(http, run_id, "retry-completed").status_code == 409


def test_phase035_report_retry_fences_lost_ack_and_concurrent_requests(
    system, monkeypatch
):
    http, provider, _ = system
    provider.truncate_report = True
    run_id = submit(http, "p35-report-fail")["id"]
    waiting = wait_for(http, run_id, "awaiting_approval")["pending"]
    assert decide(http, run_id, waiting["version"]).status_code == 202
    failed = wait_for(http, run_id, "failed")
    native_terminal(http, run_id)
    research = failed["research"]
    assert research and not failed["report"]
    attempts = []
    actual = retry_module._rewind

    def intermittent(target, cut):
        attempts.append(cut)
        if len(attempts) == 1:
            raise ConnectionError("fixture failure before native rewind")
        actual(target, cut)
        raise ConnectionError("fixture lost acknowledgement after native rewind")

    monkeypatch.setattr(retry_module, "_rewind", intermittent)
    assert retry(http, run_id, "report-retry").status_code == 503
    assert read(http, run_id)["status"] == "retry_pending"
    provider.truncate_report = False
    report_gate = provider.block("report")
    with ThreadPoolExecutor(max_workers=4) as pool:
        answers = list(
            pool.map(
                lambda key: retry(http, run_id, key).status_code,
                ["report-retry", "report-retry", "other-key", "report-retry"],
            )
        )
    assert answers[2] == 409
    assert all(answers[i] in {202, 503} for i in (0, 1, 3))
    assert report_gate.entered.wait(15)
    stale = runs.execution_generation.set((run_id, 0))
    try:
        with pytest.raises(dbos_error.DBOSWorkflowConflictIDError):
            runs.check_active(run_id)
    finally:
        runs.execution_generation.reset(stale)
        report_gate.release.set()
    finished = wait_for(http, run_id, "completed")
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    assert finished["generation"] == 1 and finished["research"] == research
    assert finished["usage"]["calls_started"] == failed["usage"]["calls_started"] + 1
    assert (
        provider.calls["report"] == 2
        and provider.calls["public_lookup"] == provider.calls["knowledge_lookup"] == 1
    )
    assert retry(http, run_id, "report-retry").status_code == 202


def test_phase035_specialist_retry_preserves_committed_sibling_and_budget(
    system, monkeypatch
):
    http, provider, _ = system
    monkeypatch.setenv("POR_MAX_MODEL_CALLS", "10")
    gate = provider.block("knowledge_final")
    provider.fail_component = "knowledge_final"
    run_id = submit(http, "p35-specialist-fail")["id"]
    approval = wait_for(http, run_id, "awaiting_approval")["pending"]
    assert decide(http, run_id, approval["version"]).status_code == 202
    assert gate.entered.wait(16)
    eventually(
        lambda: any(
            step["function_name"] == "por.specialist" and step.get("error") is None
            for step in runs.client().list_workflow_steps(run_id)
        )
    )
    gate.release.set()
    failed = wait_for(http, run_id, "failed")
    native_terminal(http, run_id)
    assert failed["usage"]["models_unconfirmed"] == 1
    provider.fail_component = None
    assert retry(http, run_id, "specialist-retry").status_code == 202
    finished = wait_for(http, run_id, "completed")
    assert (
        provider.calls["manager_dispatch"]
        == provider.calls["public_lookup"]
        == provider.calls["public_final"]
        == 1
    )
    assert provider.calls["knowledge_lookup"] == provider.calls["knowledge_final"] == 2
    assert (
        finished["usage"]["calls_started"] == 10
        and finished["usage"]["models_unconfirmed"] == 1
    )
    assert (
        finished["usage"]["tool_calls"] == 3
        and len(finished["research"]["specialist_ids"]) == 2
    )


def test_phase035_retry_cannot_reset_exhausted_call_allowance(system, monkeypatch):
    http, provider, _ = system
    monkeypatch.setenv("POR_MAX_MODEL_CALLS", "8")
    provider.truncate_report = True
    run_id = submit(http, "p35-budget-fail")["id"]
    pending = wait_for(http, run_id, "awaiting_approval")["pending"]
    assert decide(http, run_id, pending["version"]).status_code == 202
    assert wait_for(http, run_id, "failed")["usage"]["calls_started"] == 8
    native_terminal(http, run_id)
    provider.truncate_report = False
    assert retry(http, run_id, "budget-retry").status_code == 202
    stopped = wait_for(http, run_id, "failed")
    assert (
        stopped["error"]["kind"] == "CallLimitReached"
        and stopped["usage"]["calls_started"] == 8
    )
    assert provider.calls["report"] == 1
    native_terminal(http, run_id)
    assert retry(http, run_id, "budget-retry-again").status_code == 409


L2 = {"l2": True, "l2_trigger_tokens": 1, "l2_keep_recent_turns": 1}
MANAGER_L2 = {**L2, "compact_specialist": False}
SPECIALIST_L2 = {**L2, "compact_manager": False, "long_case": True}


def summary_receipts(record):
    return [
        receipt
        for receipt in record["usage"]["receipts"]
        if receipt["component"] == "research_summary"
    ]


@pytest.mark.parametrize("system", [MANAGER_L2], indirect=True)
def test_phase036_manager_summary_replays_without_a_second_model_call(system):
    http, provider, worker = system
    gate = provider.block("manager_compacted_final")
    run_id = submit(http, "p36-l2-commit")["id"]
    approval = wait_for(http, run_id, "awaiting_approval")["pending"]
    assert decide(http, run_id, approval["version"]).status_code == 202
    assert gate.entered.wait(20)

    committed = [
        step
        for step in runs.client().list_workflow_steps(run_id)
        if step["function_name"] == "por.research_summary" and not step.get("error")
    ]
    assert len(committed) == 1
    worker.kill()
    gate.release.set()
    worker.start()

    finished = wait_for(http, run_id, "completed")
    assert provider.calls["research_summary"] == 1
    assert len(provider.summary_requests) == 1
    assert provider.calls["manager_compacted_final"] == 2
    assert provider.compacted_manager_inputs and all(
        called_tools(messages) == ["read_evidence"]
        for messages in provider.compacted_manager_inputs
    )
    receipts = summary_receipts(finished)
    assert len(receipts) == 1 and receipts[0]["status"] == "returned"
    assert receipts[0]["estimated_input_tokens"] > 0
    assert receipts[0]["input_tokens"] == 12 and receipts[0]["invocation_id"]
    assert len(finished["research"]["evidence"]) == 7


@pytest.mark.parametrize("system", [MANAGER_L2], indirect=True)
def test_phase036_manager_summary_regenerates_before_its_commit(system):
    http, provider, worker = system
    gate = provider.block("research_summary")
    run_id = submit(http, "p36-l2-regen")["id"]
    approval = wait_for(http, run_id, "awaiting_approval")["pending"]
    assert decide(http, run_id, approval["version"]).status_code == 202
    assert gate.entered.wait(20)
    worker.kill()
    gate.release.set()
    worker.start()

    finished = wait_for(http, run_id, "completed")
    assert provider.calls["research_summary"] == 2
    assert len(provider.summary_requests) == 2
    receipts = summary_receipts(finished)
    assert len(receipts) == 2
    assert sorted(receipt["status"] for receipt in receipts) == [
        "returned",
        "unconfirmed",
    ]
    assert finished["usage"]["models_unconfirmed"] >= 1
    assert any(
        step["function_name"] == "por.research_summary" and not step.get("error")
        for step in runs.client().list_workflow_steps(run_id)
    )
    assert len(provider.compacted_manager_inputs) == 1


@pytest.mark.parametrize("system", [SPECIALIST_L2], indirect=True)
def test_phase036_specialist_compaction_recovers_as_one_agent_step(system):
    http, provider, worker = system
    gate = provider.block("l2_public_final")
    run_id = submit(http, "p36-l2-specialist")["id"]
    approval = wait_for(http, run_id, "awaiting_approval")["pending"]
    assert decide(http, run_id, approval["version"]).status_code == 202
    assert gate.entered.wait(25)
    worker.kill()
    gate.release.set()
    worker.start()

    finished = wait_for(http, run_id, "completed")
    steps = runs.client().list_workflow_steps(run_id)
    assert not any(step["function_name"] == "por.research_summary" for step in steps)
    assert any(
        step["function_name"] == "por.specialist" and not step.get("error")
        for step in steps
    )
    assert provider.calls["knowledge_lookup"] == provider.calls["knowledge_final"] == 1
    assert provider.calls["l2_public_lookup"] == 2
    assert provider.calls["l2_public_final"] == 2
    assert provider.calls["research_summary"] == 2
    public = [row for row in finished["agent_calls"] if row["role"] == "public_web"]
    assert {row["status"] for row in public} == {"completed", "unconfirmed"}
    receipts = summary_receipts(finished)
    assert len(receipts) == 2 and all(receipt["invocation_id"] for receipt in receipts)
    assert len(finished["research"]["evidence"]) == 7

