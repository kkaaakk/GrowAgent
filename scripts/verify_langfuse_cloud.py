"""Verify real Langfuse Cloud ingestion with synthetic prompts only.

Required environment (never written by this script):
    LANGFUSE_PUBLIC_KEY, LANGFUSE_SECRET_KEY
    LANGFUSE_BASE_URL (optional, defaults to SDK cloud endpoint)
    LANGFUSE_TRACING_ENVIRONMENT (optional, defaults to development)
    DASHSCOPE_API_KEY (for real-model scenarios A/B/C/D/E)
    POR_DATABASE_URL (postgresql+psycopg://... for a disposable verification DB)

Usage:
    python scripts/verify_langfuse_cloud.py --output .tmp/phase05_1_cloud_verify.json
    python scripts/verify_langfuse_cloud.py --check-env-only

The script never sends real resumes/personal documents. It combines real-model
runs with explicitly labelled controlled-mock runs for deterministic Handoff /
Agent-as-Tool / parallel-tool paths. Results are labelled per scenario.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

REQUIRED_ENV = (
    "LANGFUSE_PUBLIC_KEY",
    "LANGFUSE_SECRET_KEY",
    "DASHSCOPE_API_KEY",
    "POR_DATABASE_URL",
)


def missing_env() -> list[str]:
    return [name for name in REQUIRED_ENV if not os.environ.get(name, "").strip()]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", default=".tmp/phase05_1_cloud_verify.json")
    parser.add_argument("--check-env-only", action="store_true")
    args = parser.parse_args()
    missing = missing_env()
    if missing:
        print(
            json.dumps(
                {
                    "status": "not_run_missing_credentials_or_env",
                    "missing_env": missing,
                    "note": "Set these variables locally; do not commit them.",
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 2
    if args.check_env_only:
        print(json.dumps({"status": "environment_present", "missing_env": []}))
        return 0

    import httpx
    from fastapi.testclient import TestClient
    from openai import AsyncOpenAI

    from por import db, models, observability
    from por.api import app

    os.environ["OBSERVABILITY_ENABLED"] = "true"
    environment = os.environ.get("LANGFUSE_TRACING_ENVIRONMENT", "development").strip()
    token = "verify-" + uuid4().hex
    os.environ["POR_API_TOKENS"] = json.dumps({"verifier": token})
    os.environ.setdefault("POR_ENABLE_MEMORY", "true")
    os.environ["POR_ENABLE_TAVILY"] = "false"
    # Avoid requiring Zilliz/ParseX for this observability check. Model tools still run.
    os.environ["POR_ENABLE_RAG"] = "false"
    headers = {"Authorization": f"Bearer {token}"}
    sentinel = "SYNTHETIC_CLOUD_LEAK_SENTINEL_" + uuid4().hex

    original_client_factory = models.model_client
    active_mock = {"queue": []}

    def mock_factory(settings):
        async def respond(request):
            body = json.loads(request.content)
            assert not body.get("stream"), "controlled cloud mock uses non-stream"
            value = active_mock["queue"].pop(0)
            msg = {"role": "assistant", "content": value}
            finish = "stop"
            if isinstance(value, list):
                msg["content"] = None
                msg["tool_calls"] = [
                    {
                        "id": f"mock_{len(body['messages'])}_{i}_{uuid4().hex[:6]}",
                        "type": "function",
                        "function": {"name": name, "arguments": json.dumps(args)},
                    }
                    for i, (name, args) in enumerate(value)
                ]
                finish = "tool_calls"
            return httpx.Response(
                200,
                json={
                    "id": "mock",
                    "model": body["model"],
                    "created": 1,
                    "object": "chat.completion",
                    "choices": [{"index": 0, "finish_reason": finish, "message": msg}],
                    "usage": {"prompt_tokens": 11, "completion_tokens": 3, "total_tokens": 14},
                },
            )

        return AsyncOpenAI(
            api_key="mock",
            max_retries=0,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
        )

    scenarios = []

    def post_chat(client, sid, text, *, stream=False, expected=200, mode_label="real_model", name):
        response = client.post(
            "/chat",
            json={
                "session_id": sid,
                "request_id": str(uuid4()),
                "message": text,
                "stream": stream,
            },
        )
        assert response.status_code == expected, (name, response.status_code, response.text[:200])
        if expected != 200:
            run_id = response.json()["detail"]["run_id"]
            local_status = "failed" if expected == 502 else "budget_exceeded"
            agent = None
        elif stream:
            frames = [
                json.loads(line[5:].strip())
                for line in response.text.splitlines()
                if line.startswith("data: ")
            ]
            done = [f for f in frames if "answer" in f and "usage" in f][-1]
            run_id = done["run_id"]
            local_status = done["status"]
            agent = done["agent"]
        else:
            body = response.json()
            run_id, local_status, agent = body["run_id"], body["status"], body["agent"]
        detail = client.get(f"/runs/{run_id}").json()
        scenarios.append(
            {
                "name": name,
                "execution_mode": mode_label,
                "run_id": run_id,
                "session_id_raw_for_client_only": sid,
                "expected_local_status": local_status,
                "db_status": detail["status"],
                "usage": detail["usage"],
                "agent": agent,
            }
        )

    with TestClient(app, headers=headers) as client:
        lf_client = observability._controller.client
        assert lf_client is not None
        try:
            sid = client.post("/sessions", json={}).json()["session_id"]
            # A: single learning (real model)
            post_chat(
                client,
                sid,
                f"用一句话解释 Python 生成器。测试编号 {sentinel}，无需复述编号。",
                name="A_learning",
            )
            # B: single career (real model)
            post_chat(
                client,
                sid,
                "面试自我介绍中讲后端项目时最重要的三个要点是什么？请简短回答。",
                name="B_career",
            )
            # C: comprehensive task (real model decision)
            post_chat(
                client,
                sid,
                "请同时给出一条 Python 并发学习建议和一个后端简历项目描述优化建议，最后整合。",
                name="C_comprehensive_real_decision",
            )
            # D: tool-calling question over synthetic workspace/wiki, no personal docs.
            post_chat(
                client,
                sid,
                "请先调用 list_files 查看工作区文件，再简要说明当前工作区里有哪些内容。",
                name="D_tool_question",
            )
            # E: multi-turn continuation (two turns already share sid; add one follow-up).
            post_chat(client, sid, "刚才你说的第一点能再简短一些吗？", name="E_multi_turn")
            # F: deterministic budget-exceeded abnormal task.
            old_limit = os.environ.get("POR_MAX_MODEL_CALLS")
            os.environ["POR_MAX_MODEL_CALLS"] = "1"
            try:
                post_chat(
                    client,
                    sid,
                    "预算超限验证。",
                    expected=429,
                    name="F_budget_exceeded",
                )
            finally:
                if old_limit is None:
                    os.environ.pop("POR_MAX_MODEL_CALLS", None)
                else:
                    os.environ["POR_MAX_MODEL_CALLS"] = old_limit

            # Controlled real-Langfuse ingestion for exact topology checks; mock model marked.
            models.model_client = mock_factory
            try:
                active_mock["queue"] = [
                    '{"route":"learning"}',
                    [("transfer_to_manager", {})],
                    "controlled manager answer",
                ]
                post_chat(
                    client,
                    sid,
                    "controlled handoff path",
                    mode_label="controlled_mock",
                    name="supplement_handoff",
                )
                active_mock["queue"] = [
                    '{"route":"manager"}',
                    [("ask_learning", {"input": "subtask"}), ("ask_career", {"input": "job"})],
                    "child learning",
                    "child career",
                    "controlled integrated answer",
                ]
                post_chat(
                    client,
                    sid,
                    "controlled parallel delegation path",
                    mode_label="controlled_mock",
                    name="supplement_agent_as_tool_parallel",
                )
                active_mock["queue"] = [
                    '{"route":"learning"}',
                    [("list_files", {"path": "."}), ("list_files", {"path": "."})],
                    "controlled concurrent tool answer",
                ]
                post_chat(
                    client,
                    sid,
                    "controlled same-tool parallel path",
                    mode_label="controlled_mock",
                    name="supplement_concurrent_tools",
                )
            finally:
                models.model_client = original_client_factory

            observability.flush()
            time.sleep(2)

            results = []
            for item in scenarios:
                trace_id = lf_client.create_trace_id(
                    seed=f"growagent-run:{item['run_id']}"
                )
                observations = []
                deadline = time.time() + 90
                while time.time() < deadline:
                    response = lf_client.api.observations.get_many(
                        trace_id=trace_id,
                        fields="core,basic,io,metadata,model,usage,metrics,trace_context",
                        limit=1000,
                    )
                    observations = [
                        obs.model_dump(mode="json")
                        for obs in response.data
                        if obs.trace_id == trace_id
                    ]
                    if len(observations) > 0 and any(
                        obs["name"] == "growagent.run" for obs in observations
                    ):
                        break
                    time.sleep(2)
                # Root/span counts can continue arriving for a few seconds.
                time.sleep(5)
                response = lf_client.api.observations.get_many(
                    trace_id=trace_id,
                    fields="core,basic,io,metadata,model,usage,metrics,trace_context",
                    limit=1000,
                )
                observations = [
                    obs.model_dump(mode="json")
                    for obs in response.data
                    if obs.trace_id == trace_id
                ]
                roots = [obs for obs in observations if obs["name"] == "growagent.run"]
                gens = [obs for obs in observations if obs["type"] == "generation"]
                receipts = [
                    r for r in item["usage"].get("receipts", []) if r["kind"] == "model"
                ]
                ids = {obs["id"] for obs in observations}
                tree_ok = len(roots) == 1 and all(
                    obs["parent_observation_id"] is None
                    or obs["parent_observation_id"] in ids
                    for obs in observations
                    if obs["name"] != "growagent.run"
                )
                def token_sum(obs_list, key):
                    vals = [
                        (obs.get("usage_details") or {}).get(key)
                        for obs in obs_list
                    ]
                    ints = [v for v in vals if type(v) is int]
                    return sum(ints) if ints else 0

                token_ok = all(
                    token_sum(gens, key) == sum(
                        r.get(key, 0) for r in receipts
                    )
                    for key in ("input_tokens", "output_tokens", "total_tokens")
                )
                missing_gen_usage = sum(
                    1
                    for obs in gens
                    if "total_tokens" not in (obs.get("usage_details") or {})
                )
                count_ok = (
                    len(gens) == len(receipts)
                    and missing_gen_usage == item["usage"].get("unknown_model_usage")
                )
                io_ok = all(
                    obs.get("input") is None and obs.get("output") is None
                    for obs in observations
                )
                serialized = json.dumps(observations, ensure_ascii=False, default=str)
                forbidden_ok = all(
                    marker not in serialized
                    for marker in (
                        sentinel,
                        item["session_id_raw_for_client_only"],
                        os.environ.get("LANGFUSE_SECRET_KEY", ""),
                        os.environ.get("DASHSCOPE_API_KEY", ""),
                    )
                    if marker
                )
                session_ok = all(
                    obs.get("session_id") is None
                    or obs.get("session_id") != item["session_id_raw_for_client_only"]
                    for obs in observations
                )
                results.append(
                    {
                        "name": item["name"],
                        "execution_mode": item["execution_mode"],
                        "run_id": item["run_id"],
                        "trace_id": trace_id,
                        "cloud_observations": len(observations),
                        "cloud_generations": len(gens),
                        "local_model_receipts": len(receipts),
                        "cloud_root_status": roots[0].get("status_message") if roots else None,
                        "expected_local_status": item["expected_local_status"],
                        "db_status": item["db_status"],
                        "tree_ok": tree_ok,
                        "generation_count_ok": count_ok,
                        "token_reconciliation_ok": token_ok,
                        "io_absent": io_ok,
                        "forbidden_markers_absent": forbidden_ok,
                        "session_anonymized": session_ok,
                        "verified": bool(
                            roots
                            and tree_ok
                            and count_ok
                            and token_ok
                            and io_ok
                            and forbidden_ok
                            and session_ok
                        ),
                    }
                )
            output = Path(args.output)
            output.parent.mkdir(parents=True, exist_ok=True)
            report = {
                "verification_type": "langfuse_cloud_live",
                "environment": environment,
                "all_verified": all(r["verified"] for r in results),
                "scenarios": results,
            }
            output.write_text(
                json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return 0 if report["all_verified"] else 1
        finally:
            awaitable = observability.shutdown(5.0)
            import asyncio

            asyncio.run(awaitable)
            db.engine().dispose()


if __name__ == "__main__":
    raise SystemExit(main())
