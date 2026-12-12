"""Exercise the native Runner, specialist tools and report through the API and CLI."""

import json
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from openai import AsyncOpenAI

from por import runtime
from por.api import app
from por.cli import main


class ReplayProvider:
    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.report = (
            "# 舆情报告\n\n争议公开，监管随后表态。[WEB-01、WEB-04]\n\n合成企业内部资料可用于演练。[KB-01]"
            "\n\n### 证据索引\n[WEB-05] 模型自行添加的索引"
        )
        self.report_finish = "stop"
        self.omit_first_usage = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/chat/completions"
        payload = json.loads(request.content)
        self.requests.append(payload)
        assert payload["thinking"] == {"type": "disabled"}
        names = {tool["function"]["name"] for tool in payload.get("tools", [])}
        instructions = payload["messages"][0]["content"]
        has_tool_output = any(
            message["role"] == "tool" for message in payload["messages"]
        )
        finish = "stop"
        content = None
        calls = []

        if "你负责企业突发舆情研究" in instructions:
            if has_tool_output:
                assert not names
                content = "公开事实 [WEB-01]。基于合成企业内部资料的演练建议 [KB-01]。"
            else:
                assert names == {"research_public_web", "research_knowledge_base"}
                calls = [
                    ("research_public_web", {"input": "核对公开事件"}),
                    ("research_knowledge_base", {"input": "查找合成响应手册"}),
                ]
        elif "你负责网络检索" in instructions:
            if has_tool_output:
                assert not names
                content = "公开报道回顾了争议的起点。[WEB-01]"
            else:
                assert names == {"search_public_evidence"}
                calls = [("search_public_evidence", {"topic": "all"})]
        elif "你负责知识库检索" in instructions:
            if has_tool_output:
                assert not names
                content = "合成企业内部资料提供演练手册。[KB-01]"
            else:
                assert names == {"search_knowledge_evidence"}
                calls = [("search_knowledge_evidence", {"topic": "all"})]
        else:
            assert not names
            assert "证据记录" in payload["messages"][-1]["content"]
            content = self.report
            finish = self.report_finish

        message = {"role": "assistant", "content": content}
        if calls:
            finish = "tool_calls"
            message["tool_calls"] = [
                {
                    "id": f"call_{len(self.requests)}_{index}",
                    "type": "function",
                    "function": {
                        "name": name,
                        "arguments": json.dumps(arguments, ensure_ascii=False),
                    },
                }
                for index, (name, arguments) in enumerate(calls)
            ]
        response = {
            "id": f"chatcmpl-{len(self.requests)}",
            "object": "chat.completion",
            "created": 1,
            "model": payload["model"],
            "choices": [{"index": 0, "message": message, "finish_reason": finish}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
        }
        if self.omit_first_usage and len(self.requests) == 1:
            del response["usage"]
        return httpx.Response(200, json=response)


@pytest.fixture
def provider(monkeypatch, tmp_path):
    replay = ReplayProvider()

    def connect(settings):
        return AsyncOpenAI(
            base_url="https://provider.test",
            api_key="test-key",
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(replay)),
            max_retries=0,
        )

    monkeypatch.setattr(runtime, "model_client", connect)
    monkeypatch.setenv("POR_RUN_DIR", str(tmp_path))
    monkeypatch.setenv("POR_PROVIDER", "deepseek")
    monkeypatch.setenv("POR_MODEL", "deepseek-flash")
    monkeypatch.delenv("POR_TOKEN_LIMIT", raising=False)
    return replay


def test_api_runs_native_specialists_and_persists_citable_report(provider, tmp_path):
    with TestClient(app) as client:
        assert client.get("/health").json() == {"status": "ok"}
        response = client.post("/runs", json={"focus": "  知情权  "})
        assert response.status_code == 201, response.text
        record = response.json()
        assert client.get(f"/runs/{record['id']}").json() == record

    assert record["status"] == "completed"
    assert record["request"]["focus"] == "知情权"
    assert record["case_version"] == "xibei-2025-09.v1"
    assert record["configuration"]["model"] == "deepseek-flash"
    assert record["duration_ms"] >= 0
    sources = {item["id"]: item for item in record["evidence"]}
    assert len(sources) == len(record["evidence"]) == 7
    assert record["report"]["citations"] == ["WEB-01", "WEB-04", "KB-01"]
    assert "[WEB-01]、[WEB-04]" in record["report"]["markdown"]
    assert record["report"]["markdown"].count("证据索引") == 1
    assert sources["WEB-01"]["url"] in record["report"]["markdown"]
    assert sources["KB-01"]["kind"] == "synthetic_internal"
    assert sources["KB-01"]["locator"] in record["report"]["markdown"]
    assert record["usage"]["calls_started"] == len(provider.requests) == 7
    assert record["usage"]["calls_returned"] == 7
    assert record["usage"]["total_tokens"] == 140
    assert record["usage"]["complete"] is True
    assert {r["component"] for r in record["usage"]["receipts"]} == {
        "manager",
        "public_web",
        "knowledge_base",
        "report",
    }
    saved = (tmp_path / f"{record['id']}.json").read_text(encoding="utf-8")
    assert json.loads(saved) == record
    assert "test-key" not in saved


def test_cli_prints_markdown_and_reads_same_run(provider, tmp_path, capsys):
    assert main(["run", "--case", "xibei-2025-09"]) == 0
    output = capsys.readouterr()
    assert "# 舆情报告" in output.out
    assert "证据索引" in output.out
    (path,) = tmp_path.glob("*.json")
    assert main(["show", path.stem]) == 0
    assert json.loads(capsys.readouterr().out)["id"] == path.stem


@pytest.mark.parametrize("bad_output", ["unknown_citation", "index_only", "truncated"])
def test_unverified_or_truncated_report_leaves_failure_record(provider, bad_output):
    if bad_output == "unknown_citation":
        provider.report = provider.report.replace("WEB-01", "WEB-99")
    elif bad_output == "index_only":
        provider.report = "# 报告\n正文没有引用。\n## 证据索引\n[WEB-01] [KB-01]"
    else:
        provider.report_finish = "length"
    with TestClient(app) as client:
        response = client.post("/runs", json={})
        assert response.status_code == 502
        run_id = response.json()["detail"]["run_id"]
        failed = client.get(f"/runs/{run_id}").json()

    assert failed["status"] == "failed"
    assert failed["error"]["stage"] == "report"
    assert failed["error"]["kind"] == "InvalidReport"
    assert failed["conclusion"] and failed["evidence"]
    assert failed["report"] is None
    assert failed["usage"]["total_tokens"] == 140


@pytest.mark.parametrize(
    ("limit", "expected_calls", "stage"), [(20, 1, "research"), (120, 6, "report")]
)
def test_settled_token_threshold_blocks_new_model_calls(
    provider, monkeypatch, limit, expected_calls, stage
):
    monkeypatch.setenv("POR_TOKEN_LIMIT", str(limit))
    with TestClient(app) as client:
        response = client.post("/runs", json={})
        assert response.status_code == 502, response.text
        run_id = response.json()["detail"]["run_id"]
        record = client.get(f"/runs/{run_id}").json()

    assert record["error"]["stage"] == stage
    assert record["error"]["kind"] == "TokenLimitReached"
    assert record["usage"]["calls_started"] == len(provider.requests) == expected_calls
    assert record["usage"]["total_tokens"] == limit


def test_missing_provider_usage_is_unknown(provider):
    provider.omit_first_usage = True
    with TestClient(app) as client:
        response = client.post("/runs", json={})
    assert response.status_code == 201, response.text
    usage = response.json()["usage"]
    assert usage["calls_returned"] == 7
    assert usage["complete"] is False
    assert usage["receipts"][0]["total_tokens"] is None
    assert usage["total_tokens"] == 120


def test_invalid_case_and_unknown_run_avoid_model_calls(provider):
    with TestClient(app) as client:
        assert client.post("/runs", json={"case_id": "unknown"}).status_code == 422
        assert client.get(f"/runs/{uuid4()}").status_code == 404
    assert not provider.requests
