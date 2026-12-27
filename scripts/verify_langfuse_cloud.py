"""Verify real Langfuse Cloud ingestion with synthetic prompts only.

Required environment (never written by this script):
    LANGFUSE_PUBLIC_KEY, LANGFUSE_SECRET_KEY
    LANGFUSE_BASE_URL (US project: https://us.cloud.langfuse.com)
    LANGFUSE_TRACING_ENVIRONMENT (optional, defaults to development)
    DASHSCOPE_API_KEY (for real-model scenarios A-F)
    POR_DATABASE_URL (postgresql+psycopg://... pointing to a LOCAL disposable PostgreSQL
        server on 127.0.0.1/localhost; a fresh temporary database is created inside it
        and dropped at the end. Refuses non-loopback hosts to protect production DBs.)

Usage:
    python scripts/verify_langfuse_cloud.py --output .tmp/phase05_1_cloud_verify.json
    python scripts/verify_langfuse_cloud.py --check-env-only

The script never sends real resumes/personal documents. It combines real-model
runs ("execution_mode": "real_model") with explicitly labelled controlled-mock
runs ("execution_mode": "controlled_mock") for deterministic Handoff / parallel
Agent-as-Tool / cancellation / exception / budget paths. All traces go to real
Langfuse Cloud and are read back via the v2 observations REST API (not local SDK
callbacks). No secret values are printed or written to output files.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import sys
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import httpx
from openai import AsyncOpenAI
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

REQUIRED_ENV = (
    "LANGFUSE_PUBLIC_KEY",
    "LANGFUSE_SECRET_KEY",
    "DASHSCOPE_API_KEY",
    "POR_DATABASE_URL",
)

ALL_FIELDS = (
    "core,basic,time,io,metadata,model,usage,metrics,trace_context"
)

# Whitelist mirror from src/por/observability.py plus server-added OTel scope/resource
# metadata keys observed from Langfuse Cloud v4 responses.
SDK_METADATA_KEYS = {
    "runId",
    "sessionHash",
    "route",
    "agent",
    "previousAgent",
    "fromAgent",
    "toAgent",
    "toolName",
    "callId",
    "component",
    "model",
    "status",
    "errorType",
    "degraded",
    "latencyMs",
    "ttftMs",
    "durationMs",
    "answerReadyMs",
    "savedMs",
    "firstResponseMs",
    "firstResponseKind",
    "stream",
    "resets",
    "modelCalls",
    "toolCalls",
    "searchCalls",
    "inputTokens",
    "outputTokens",
    "totalTokens",
    "unknownModelUsage",
    "unknownUsage",
    "incomplete",
    "receiptKind",
}
SERVER_METADATA_EXACT = {
    "scope.attributes.public_key",
    "scope.version",
    "scope.name",
}
SERVER_METADATA_PREFIXES = ("resourceAttributes.",)


def _safe_db_info(url_str: str) -> dict:
    url = make_url(url_str)
    return {
        "driver": url.drivername,
        "host": url.host,
        "port": url.port,
        "database": url.database,
        "password_set": bool(url.password),
    }


def missing_env() -> list[str]:
    return [name for name in REQUIRED_ENV if not os.environ.get(name, "").strip()]


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace(
        "+00:00", "Z"
    )


class SSEByteStream(httpx.AsyncByteStream):
    """Async byte stream with real delays between SSE events (tests TTFT)."""

    def __init__(self, events: list[bytes], gap_s: float = 0.06, tail_block=None):
        self._events = events
        self._gap_s = gap_s
        self._tail_block = tail_block

    async def __aiter__(self):
        for i, raw in enumerate(self._events):
            yield raw
            if i < len(self._events) - 1:
                await asyncio.sleep(self._gap_s)
        if self._tail_block is not None:
            await self._tail_block()


class ControlledMock:
    """Deterministic model responder for controlled_mock scenarios only.

    Memory (`max_tokens == 8000`) and history-summary (`max_tokens == 800`, no
    tools) system calls are answered by fixed synthetic responses without
    consuming business scenario steps, so auxiliary post-processing never steals
    a business model response or leaves spurious unconfirmed receipts.
    """

    def __init__(self):
        self.handler = None  # None -> use real provider
        self.block_started: asyncio.Event | None = None
        self.extra_forbidden: list[str] = []
        self.tool_arg_forbidden: str = (
            "memory/TOOL_ARG_SECRET_" + uuid4().hex + ".md"
        )
        self.extra_forbidden.append(self.tool_arg_forbidden)

    def client(self, settings):
        if self.handler is None:
            return self.real_factory(settings)
        return AsyncOpenAI(
            api_key="controlled-mock-key",
            max_retries=0,
            http_client=httpx.AsyncClient(
                transport=httpx.MockTransport(self._respond)
            ),
        )

    @staticmethod
    def _is_memory_call(body: dict) -> bool:
        return body.get("max_tokens") == 8000 and not body.get("tools")

    @staticmethod
    def _is_summary_call(body: dict) -> bool:
        return body.get("max_tokens") == 800 and not body.get("tools")

    @staticmethod
    def _is_router_call(body: dict) -> bool:
        return not body.get("tools")

    async def _respond(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if self._is_memory_call(body):
            value = json.dumps(
                {"profile": "# 用户画像\n合成测试画像", "progress": "# 进展\n合成测试进展"},
                ensure_ascii=False,
            )
        elif self._is_summary_call(body) and self.handler is not None:
            value = "合成历史摘要：用户在测试生成器与项目要点。"
        else:
            value = self.handler(body) if self.handler is not None else "mock ok"
        return await self._build_response(body, value)

    async def _build_response(self, body: dict, value) -> httpx.Response:
        model = body.get("model", "mock-model")
        meta = {
            "id": f"cm_{uuid4().hex[:10]}",
            "model": model,
            "created": 1700000000,
        }
        usage = {"prompt_tokens": 11, "completion_tokens": 3, "total_tokens": 14}
        is_stream = bool(body.get("stream"))

        if isinstance(value, dict) and "__http_error__" in value:
            secret_msg = "MOCK_PROVIDER_SECRET_MESSAGE_" + uuid4().hex
            self.extra_forbidden.append(secret_msg)
            # Sleep slightly so the failed span duration exceeds Windows clock tick.
            await asyncio.sleep(0.04)
            return httpx.Response(
                int(value["__http_error__"]),
                json={
                    "error": {
                        "message": secret_msg,
                        "type": "mock_upstream_error",
                        "code": "mock_503",
                    }
                },
            )
        if isinstance(value, dict) and "__block_after_delta__" in value:
            started = asyncio.Event()
            self.block_started = started

            async def tail():
                started.set()
                await asyncio.Event().wait()

            ev1 = self._sse_bytes(
                meta,
                {
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": None,
                            "delta": {"role": "assistant", "content": "partial token"},
                        }
                    ]
                },
            )
            return httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream"},
                stream=SSEByteStream([ev1], gap_s=0.05, tail_block=tail),
            )

        await asyncio.sleep(0.05 if is_stream else 0.035)
        finish = "stop"
        calls = None
        content = None
        if isinstance(value, dict):
            content = value.get("content")
            calls = value.get("tools")
        elif isinstance(value, list):
            calls = value
        else:
            content = str(value)

        msg = {"role": "assistant", "content": content}
        if calls is not None:
            finish = "tool_calls"
            msg["content"] = content
            msg["tool_calls"] = [
                {
                    "id": f"call_cm_{uuid4().hex[:12]}_{i}",
                    "type": "function",
                    "function": {
                        "name": name,
                        "arguments": json.dumps(args, ensure_ascii=False),
                    },
                }
                for i, (name, args) in enumerate(calls)
            ]

        if not is_stream:
            return httpx.Response(
                200,
                json={
                    **meta,
                    "object": "chat.completion",
                    "choices": [
                        {"index": 0, "finish_reason": finish, "message": msg}
                    ],
                    "usage": usage,
                },
            )

        chunk_msg = dict(msg)
        tool_calls = chunk_msg.get("tool_calls") or []
        for i, call in enumerate(tool_calls):
            call["index"] = i
        chunks = [
            {
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": None,
                        "delta": chunk_msg,
                    }
                ]
            },
            {"choices": [{"index": 0, "finish_reason": finish, "delta": {}}]},
            {"choices": [], "usage": usage},
        ]
        events = [
            self._sse_bytes(
                meta, {**chunk, "object": "chat.completion.chunk"}
            )
            for chunk in chunks
        ]
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            stream=SSEByteStream(events, gap_s=0.06),
        )

    @staticmethod
    def _sse_bytes(meta: dict, payload: dict) -> bytes:
        data = json.dumps({**meta, **payload}, ensure_ascii=False)
        return f"data: {data}\n\n".encode() + (
            b"data: [DONE]\n\n" if payload.get("choices") == [] else b""
        )


class CloudReader:
    """Reads raw v2 observations JSON from Langfuse Cloud via Basic Auth."""

    def __init__(self, base_url: str, public_key: str, secret_key: str):
        self.base_url = base_url.rstrip("/")
        self.client = httpx.Client(
            base_url=self.base_url,
            auth=(public_key, secret_key),
            timeout=httpx.Timeout(30.0, connect=15.0),
        )

    def close(self):
        self.client.close()

    def _query(self, params: dict) -> list[dict]:
        rows: list[dict] = []
        cursor = None
        while True:
            p = dict(params)
            if cursor:
                p["cursor"] = cursor
            resp = self.client.get("/api/public/v2/observations", params=p)
            if resp.status_code != 200:
                raise RuntimeError(
                    f"v2 observations query failed http={resp.status_code} body={resp.text[:200]}"
                )
            payload = resp.json()
            rows.extend(payload.get("data") or [])
            cursor = (payload.get("meta") or {}).get("cursor")
            if not cursor:
                return rows

    def trace_observations(
        self, trace_id: str, start_dt: datetime, end_dt: datetime
    ) -> list[dict]:
        rows = self._query(
            {
                "traceId": trace_id,
                "fields": ALL_FIELDS,
                "limit": 1000,
                "fromStartTime": _iso(start_dt),
                "toStartTime": _iso(end_dt),
            }
        )
        return [r for r in rows if r.get("traceId") == trace_id]

    def session_observations(
        self, session_hash: str, start_dt: datetime, end_dt: datetime
    ) -> list[dict]:
        rows = self._query(
            {
                "sessionId": session_hash,
                "fields": ALL_FIELDS,
                "limit": 1000,
                "fromStartTime": _iso(start_dt),
                "toStartTime": _iso(end_dt),
            }
        )
        return [r for r in rows if r.get("sessionId") == session_hash]

    def window_observations(
        self, start_dt: datetime, end_dt: datetime, environment: str
    ) -> list[dict]:
        return self._query(
            {
                "fields": ALL_FIELDS,
                "limit": 1000,
                "environment": environment,
                "fromStartTime": _iso(start_dt),
                "toStartTime": _iso(end_dt),
            }
        )


def _meta(obs: dict) -> dict:
    m = obs.get("metadata")
    return m if isinstance(m, dict) else {}


def children_of(obs: list[dict], parent_id: str) -> list[dict]:
    return [o for o in obs if o.get("parentObservationId") == parent_id]


def _usage_num(usage: dict, key: str) -> int:
    v = (usage or {}).get(key)
    return v if type(v) is int else 0


def _build_tree_lines(obs: list[dict], root_id: str) -> list[str]:
    children: dict[str, list[dict]] = {}
    by_id = {o["id"]: o for o in obs}
    root = by_id.get(root_id)
    for o in obs:
        pid = o.get("parentObservationId")
        if o["id"] == root_id:
            continue
        if pid not in by_id:
            pid = root_id
        children.setdefault(pid, []).append(o)
    for kids in children.values():
        kids.sort(key=lambda x: (x.get("startTime") or "", x.get("name") or ""))

    lines: list[str] = []

    def render(node: dict, prefix: str, is_last: bool, is_root: bool = False):
        label = f"{node['name']} [{node.get('type')}]"
        meta = _meta(node)
        extras = []
        for k in ("status", "model", "latencyMs", "ttftMs", "unknownUsage"):
            if k in meta:
                extras.append(f"{k}={meta[k]}")
        ud = node.get("usageDetails") or {}
        if node.get("type") == "GENERATION" and ud:
            extras.append(f"tokens={ud.get('input')}/{ud.get('output')}/{ud.get('total')}")
        level = node.get("level")
        if level and level != "DEFAULT":
            extras.append(f"level={level}")
        if extras:
            label += " (" + ", ".join(extras) + ")"
        if is_root:
            lines.append(label)
            child_prefix = ""
        else:
            lines.append(prefix + ("└─ " if is_last else "├─ ") + label)
            child_prefix = prefix + ("   " if is_last else "│  ")
        kids = children.get(node["id"], [])
        for i, kid in enumerate(kids):
            render(kid, child_prefix, i == len(kids) - 1)

    if root is not None:
        render(root, "", True, is_root=True)
    return lines


def _is_settled_for_run(obs: list[dict], item: dict) -> tuple[bool, str]:
    expected_gens = len(
        [r for r in (item["usage"].get("receipts") or []) if r.get("kind") == "model"]
    )
    roots = [o for o in obs if o.get("name") == "growagent.run"]
    if len(roots) != 1:
        return False, f"roots={len(roots)}"
    root = roots[0]
    gens = [o for o in obs if o.get("type") == "GENERATION"]
    if len(gens) != expected_gens:
        return False, f"gens={len(gens)} expected={expected_gens} total_obs={len(obs)}"
    for o in obs:
        if not o.get("endTime"):
            return False, "observation missing endTime"
        st = _meta(o).get("status")
        if st == "running" or o.get("statusMessage") in (None, "", "running"):
            return False, f"unfinished metadata/status on {o.get('name')}"
    rm = _meta(root)
    if rm.get("status") in (None, "running") or root.get("statusMessage") != rm.get("status"):
        return False, f"root status not final: {rm.get('status')} sm={root.get('statusMessage')}"
    if expected_gens != len(gens):
        return False, "gens mismatch"
    return True, "settled"


def evaluate_scenario(item: dict, obs: list[dict]) -> dict:
    by_id = {o["id"]: o for o in obs}
    roots = [o for o in obs if o.get("name") == "growagent.run"]
    root = roots[0] if roots else {}
    root_id = root.get("id")
    ids = [o["id"] for o in obs]
    id_set = set(ids)
    gens = [o for o in obs if o.get("type") == "GENERATION"]
    usage = item["usage"] or {}
    receipts = [r for r in usage.get("receipts") or [] if r.get("kind") == "model"]
    rm = _meta(root)
    expected_status = item["expected_trace_status"]
    session_hash = item["session_hash"]

    # 1. Unique root trace per Run + deterministic trace id match.
    unique_root_ok = (
        len(roots) == 1
        and item["trace_id_matches_seed"]
        and all(o.get("traceId") == root.get("traceId") for o in obs)
        and len(ids) == len(id_set)
    )

    # 2. Session anonymized and attached.
    non_null_sessions = [o.get("sessionId") for o in obs if o.get("sessionId")]
    session_ok = (
        root.get("sessionId") == session_hash
        and bool(non_null_sessions)
        and all(s == session_hash for s in non_null_sessions)
        and all(o.get("sessionId") != item["raw_session_id"] for o in obs)
    )

    # 3. Router / Agent / Generation / Tool hierarchy and parent validity.
    non_root_parent_ok = all(
        o.get("parentObservationId") in id_set
        for o in obs
        if o["id"] != root_id
    )
    router_spans = [o for o in obs if o.get("name") == "router"]
    router_ok = all(o.get("parentObservationId") == root_id for o in router_spans)
    llm_router_ok = all(
        (not router_spans or o.get("parentObservationId") == router_spans[0]["id"])
        for o in gens
        if o.get("name") == "llm.router"
    )
    agent_ids = {o["id"] for o in obs if o.get("type") == "AGENT"}
    gen_parent_kind_ok = all(
        o.get("parentObservationId") == root_id
        or o.get("parentObservationId") == (router_spans[0]["id"] if router_spans else None)
        or o.get("parentObservationId") in agent_ids
        for o in gens
    )
    tool_parent_agent_ok = all(
        by_id[o["parentObservationId"]].get("type") == "AGENT"
        for o in obs
        if o.get("type") == "TOOL" and o.get("parentObservationId") in by_id
    )
    hierarchy_ok = (
        non_root_parent_ok and router_ok and llm_router_ok and gen_parent_kind_ok and tool_parent_agent_ok
    )

    # 4. Handoff and Agent-as-Tool actual execution relations.
    handoffs = [o for o in obs if (o.get("name") or "").startswith("handoff.")]
    handoff_checks = []
    for h in handoffs:
        hm = _meta(h)
        src = hm.get("fromAgent")
        dst = hm.get("toAgent")
        src_agents = [o for o in obs if o.get("name") == f"agent.{src}"]
        dst_agents = [o for o in obs if o.get("name") == f"agent.{dst}"]
        src_under_root = [
            a for a in src_agents if a.get("parentObservationId") == root_id
        ]
        src_handoff_status = any(
            _meta(a).get("status") == "handoff" and a.get("statusMessage") == "handoff"
            for a in src_agents
        )
        ok = (
            h.get("parentObservationId") in {a["id"] for a in src_agents}
            and bool(src_under_root)
            and src_handoff_status
            and any(d.get("parentObservationId") == root_id for d in dst_agents)
            and hm.get("fromAgent") == src
            and hm.get("toAgent") == dst
        )
        handoff_checks.append(ok)
    ask_tools = [o for o in obs if (o.get("name") or "").startswith("tool.ask_")]
    # Repeated delegation to an already-delegated specialty is legitimately a
    # tool-only span without a nested child run (run.delegated guard). Require:
    # (a) every tool.ask_* parent is an Agent, and (b) every Agent nested directly
    # under a tool.ask_<name> matches <name> exactly (never cross-wired).
    aat_tools_parent_ok = all(
        (by_id.get(t.get("parentObservationId")) or {}).get("type") == "AGENT"
        for t in ask_tools
    )
    aat_agent_match_ok = True
    for t in ask_tools:
        expected_child = f"agent.{t['name'][len('tool.ask_'):]}"
        for kid in children_of(obs, t["id"]):
            if kid.get("type") == "AGENT" and kid.get("name") != expected_child:
                aat_agent_match_ok = False
    handoff_aat_ok = all(handoff_checks) and aat_tools_parent_ok and aat_agent_match_ok

    # 5. Parallel / concurrent parent-child cross-wire checks (global invariants).
    crosswire_ok = True
    for g in gens:
        comp = _meta(g).get("component")
        if comp in ("learning", "career", "manager"):
            p = by_id.get(g.get("parentObservationId")) or {}
            if p.get("name") != f"agent.{comp}":
                crosswire_ok = False
    for t in [o for o in obs if o.get("type") == "TOOL"]:
        tagent = _meta(t).get("agent")
        p = by_id.get(t.get("parentObservationId")) or {}
        if tagent in ("learning", "career", "manager") and p.get("name") != f"agent.{tagent}":
            crosswire_ok = False

    # 6. Generation no duplicate / omission (count + per-component multiset + unknown usage).
    comp_cloud = Counter(_meta(g).get("component") for g in gens)
    comp_local = Counter(r.get("component") for r in receipts)
    missing_usage_cloud = sum(
        1 for g in gens if "total" not in (g.get("usageDetails") or {})
    )
    gen_count_ok = (
        len(gens) == len(receipts)
        and comp_cloud == comp_local
        and missing_usage_cloud == (usage.get("unknown_model_usage") or 0)
        and len({g["id"] for g in gens}) == len(gens)
    )

    # 7. Token reconciliation: cloud generations sum vs local receipts sum vs root metadata.
    cloud_tokens = {
        key: sum(
            _usage_num(g.get("usageDetails"), ck)
            for g in gens
        )
        for key, ck in (
            ("input_tokens", "input"),
            ("output_tokens", "output"),
            ("total_tokens", "total"),
        )
    }
    receipt_tokens = {
        key: sum(_usage_num(r, key) for r in receipts)
        for key in ("input_tokens", "output_tokens", "total_tokens")
    }
    root_tokens = {
        key: rm.get(rk)
        for key, rk in (
            ("input_tokens", "inputTokens"),
            ("output_tokens", "outputTokens"),
            ("total_tokens", "totalTokens"),
        )
    }
    db_tokens = {key: usage.get(key) for key in root_tokens}
    token_ok = (
        cloud_tokens == receipt_tokens
        and root_tokens == db_tokens
        and all(
            (db_tokens[k] == receipt_tokens[k])
            for k in root_tokens
        )
    )

    # 8. Timing reasonableness (TTFT, first response, total duration).
    duration_ms = rm.get("durationMs")
    first_ms = rm.get("firstResponseMs")
    answer_ms = rm.get("answerReadyMs")
    saved_ms = rm.get("savedMs")
    timing_base_ok = type(duration_ms) is int and duration_ms >= 0
    if first_ms is not None:
        timing_base_ok = (
            timing_base_ok
            and type(first_ms) is int
            and first_ms >= 0
            and first_ms <= duration_ms + 50
            and rm.get("firstResponseKind")
            in ("stream_delta", "final_delta_fallback", "non_stream_answer")
        )
    if expected_status == "completed":
        timing_base_ok = (
            timing_base_ok
            and first_ms is not None
            and type(answer_ms) is int
            and type(saved_ms) is int
            and answer_ms >= first_ms - 50
            and saved_ms >= answer_ms
            and saved_ms <= duration_ms + 50
        )
    stream_ttft_gens = []
    for g in gens:
        meta = _meta(g)
        if meta.get("ttftMs") is not None:
            stream_ttft_gens.append(
                {
                    "name": g.get("name"),
                    "ttftMs_meta": meta.get("ttftMs"),
                    "cloud_ttft_s": g.get("timeToFirstToken"),
                    "latency_s": g.get("latency"),
                }
            )
    ttft_expected = (
        item["expected_http"] == 200
        and item.get("stream")
        and expected_status == "completed"
    )
    ttft_ok = True
    if ttft_expected and item.get("expect_business_ttft", True):
        business_ttf_gens = [
            g for g in gens if _meta(g).get("component") in ("learning", "career", "manager")
            and _meta(g).get("ttftMs") is not None
        ]
        ttft_ok = (
            len(business_ttf_gens) >= 1
            and all(type(_meta(g).get("ttftMs")) is int and _meta(g)["ttftMs"] >= 0 for g in business_ttf_gens)
            and all(g.get("completionStartTime") is not None for g in business_ttf_gens)
            and all(g.get("timeToFirstToken") is not None for g in business_ttf_gens)
        )

    # 9. Abnormal/normal termination: root status + no running/unclosed spans.
    terminal_ok = (
        bool(root)
        and rm.get("status") == expected_status
        and root.get("statusMessage") == expected_status
        and item.get("db_status") is not None
        and item.get("db_status") != "running"
        and all(o.get("endTime") for o in obs)
        and all(_meta(o).get("status") != "running" for o in obs)
    )
    if expected_status == "budget_exceeded":
        terminal_ok = terminal_ok and (
            usage.get("model_calls", 0) <= item.get("expected_model_calls_max", 32)
        )
    if expected_status == "cancelled":
        terminal_ok = terminal_ok and root.get("level") == "WARNING" and all(
            g.get("level") == "WARNING"
            for g in gens
            if _meta(g).get("status") == "cancelled"
        )

    # 10. Memory post-processing must not create extra root traces.
    memory_gens = [g for g in gens if _meta(g).get("component") == "memory"]
    memory_receipts = [r for r in receipts if r.get("component") == "memory"]
    memory_root_end = root.get("endTime") or ""
    memory_no_dup_ok = (
        len(roots) == 1
        and len(memory_gens) == len(memory_receipts)
        and all(g.get("parentObservationId") == root_id for g in memory_gens)
        and all((g.get("endTime") or "") <= memory_root_end for g in memory_gens)
    )

    # 11. Sensitive field leakage checks (IO, markers, metadata keys, raw IDs/secrets).
    io_absent = all(
        o.get("input") in (None, "") and o.get("output") in (None, "") for o in obs
    )
    serialized = json.dumps(obs, ensure_ascii=False, default=str)
    forbidden_values = [
        *item["forbidden_markers"],
        item["raw_session_id"],
        item["user_id"],
        item["bearer_token"],
        os.environ.get("LANGFUSE_SECRET_KEY", ""),
        os.environ.get("LANGFUSE_PUBLIC_KEY", ""),
        os.environ.get("DASHSCOPE_API_KEY", ""),
    ]
    # Public key is a project identifier; only check secret keys and bearer secrets
    # (scope.attributes.public_key legitimately contains the project public key on Cloud).
    forbidden_values = [
        v for v in forbidden_values if v and v != os.environ.get("LANGFUSE_PUBLIC_KEY")
    ]
    leaked = sorted({v for v in forbidden_values if v in serialized})
    unexpected_meta_keys = sorted(
        {
            k
            for o in obs
            for k in (_meta(o).keys())
            if k not in SDK_METADATA_KEYS
            and k not in SERVER_METADATA_EXACT
            and not any(k.startswith(p) for p in SERVER_METADATA_PREFIXES)
        }
    )
    privacy_ok = io_absent and not leaked and not unexpected_meta_keys

    checks = {
        "unique_root_trace": unique_root_ok,
        "session_anonymized": session_ok,
        "hierarchy_ok": hierarchy_ok,
        "handoff_aat_ok": handoff_aat_ok,
        "no_parallel_crosswire": crosswire_ok,
        "generation_count_ok": gen_count_ok,
        "token_reconciliation_ok": token_ok,
        "timing_ok": timing_base_ok and ttft_ok,
        "terminal_status_ok": terminal_ok,
        "memory_no_duplicate_trace_ok": memory_no_dup_ok,
        "privacy_ok": privacy_ok,
    }
    return {
        "name": item["name"],
        "execution_mode": item["execution_mode"],
        "run_id": item["run_id"],
        "trace_id": item["trace_id"],
        "trace_url": item.get("trace_url"),
        "expected_trace_status": expected_status,
        "root_metadata_status": rm.get("status"),
        "root_status_message": root.get("statusMessage"),
        "db_status": item.get("db_status"),
        "route": rm.get("route"),
        "agent": rm.get("agent"),
        "stream": rm.get("stream"),
        "firstResponseMs": first_ms,
        "firstResponseKind": rm.get("firstResponseKind"),
        "answerReadyMs": answer_ms,
        "savedMs": saved_ms,
        "durationMs": duration_ms,
        "client_http_ms": item.get("client_http_ms"),
        "client_first_delta_ms": item.get("client_first_delta_ms"),
        "first_row_visible_s": item.get("first_row_visible_s"),
        "settled_visible_s": item.get("settled_visible_s"),
        "model_calls_business": usage.get("model_calls"),
        "tool_calls": usage.get("tool_calls"),
        "cloud_observations": len(obs),
        "cloud_generations": len(gens),
        "local_model_receipts": len(receipts),
        "unknown_model_usage_local": usage.get("unknown_model_usage"),
        "missing_usage_generations_cloud": missing_usage_cloud,
        "memory_generations": len(memory_gens),
        "cloud_tokens_sum": cloud_tokens,
        "receipt_tokens_sum": receipt_tokens,
        "root_tokens": root_tokens,
        "db_tokens": db_tokens,
        "generation_names": dict(Counter(g.get("name") for g in gens)),
        "span_statuses": dict(
            Counter(f"{o.get('name')}:{_meta(o).get('status')}" for o in obs)
        ),
        "ttft_samples": stream_ttft_gens,
        "node_count_by_type": dict(Counter(o.get("type") for o in obs)),
        "checks": checks,
        "verified": all(checks.values()),
        "diagnostics": {
            "leaked_markers_count": len(leaked),
            "leaked_marker_lengths": sorted(len(v) for v in leaked),
            "unexpected_metadata_keys": unexpected_meta_keys,
            "io_absent": io_absent,
            "cloud_nonnull_latency_count": sum(
                1 for o in obs if o.get("latency") is not None
            ),
            "cloud_nonnull_ttft_count": sum(
                1 for o in obs if o.get("timeToFirstToken") is not None
            ),
            "handoff_spans": len(handoffs),
            "ask_tool_spans": len(ask_tools),
            "delegation_tool_ids": [
                _meta(t).get("callId") for t in ask_tools
            ],
        },
        "execution_tree": _build_tree_lines(obs, root_id) if root else [],
    }


def _scenario_checks_extra(item: dict, obs: list[dict]) -> dict:
    """Scenario-specific structural expectations on top of global checks."""
    extra: dict[str, bool] = {}
    name = item["name"]
    root = next((o for o in obs if o.get("name") == "growagent.run"), {})
    root_id = root.get("id")

    def children(pid):
        return [o for o in obs if o.get("parentObservationId") == pid]

    if name == "CM1_handoff":
        learning = [o for o in obs if o.get("name") == "agent.learning"]
        manager = [o for o in obs if o.get("name") == "agent.manager"]
        hs = [o for o in obs if o.get("name") == "handoff.learning->manager"]
        extra["cm1_exact_handoff_tree"] = (
            len(learning) == 1
            and len(manager) == 1
            and len(hs) == 1
            and learning[0].get("parentObservationId") == root_id
            and manager[0].get("parentObservationId") == root_id
            and hs[0].get("parentObservationId") == learning[0]["id"]
            and _meta(learning[0]).get("status") == "handoff"
            and len([o for o in children(learning[0]["id"]) if o["type"] == "GENERATION"]) == 1
            and len([o for o in children(manager[0]["id"]) if o["type"] == "GENERATION"]) == 1
            and len([o for o in obs if o["type"] == "GENERATION"]) == 3
        )
    elif name == "CM2_parallel_delegation_tools":
        tl = [o for o in obs if o.get("name") == "tool.ask_learning"]
        tc = [o for o in obs if o.get("name") == "tool.ask_career"]
        al = [o for o in obs if o.get("name") == "agent.learning"]
        ac = [o for o in obs if o.get("name") == "agent.career"]
        tools = [o for o in obs if o.get("name") == "tool.list_files"]
        overlap = False
        if al and ac:
            ls, le = al[0].get("startTime") or "", al[0].get("endTime") or ""
            cs, ce = ac[0].get("startTime") or "", ac[0].get("endTime") or ""
            overlap = bool(ls and le and cs and ce and ls < ce and cs < le)
        manager_agents = [
            o
            for o in obs
            if o.get("name") == "agent.manager" and o.get("parentObservationId") == root_id
        ]
        mid = manager_agents[0]["id"] if manager_agents else None
        extra["cm2_parallel_topology_exact"] = (
            len(tl) == 1
            and len(tc) == 1
            and len(al) == 1
            and len(ac) == 1
            and mid is not None
            and tl[0].get("parentObservationId") == mid
            and tc[0].get("parentObservationId") == mid
            and al[0].get("parentObservationId") == tl[0]["id"]
            and ac[0].get("parentObservationId") == tc[0]["id"]
            and len(tools) == 2
            and {t.get("parentObservationId") for t in tools}
            == {al[0]["id"], ac[0]["id"]}
            and len([o for o in obs if o["type"] == "GENERATION"]) == 7
            and overlap
        )
    elif name == "CM3_concurrent_same_tools":
        tools = [o for o in obs if o.get("name") == "tool.list_files"]
        extra["cm3_two_distinct_tool_ids_same_agent"] = (
            len(tools) == 2
            and len({_meta(t).get("callId") for t in tools}) == 2
            and len({t.get("parentObservationId") for t in tools}) == 1
            and len([o for o in obs if o["type"] == "GENERATION"]) == 3
        )
    elif name == "CM4_provider_failure":
        err_gens = [
            o for o in obs if o.get("type") == "GENERATION" and _meta(o).get("status") == "error"
        ]
        extra["cm4_error_generation_marked"] = (
            len(err_gens) >= 1
            and all(_meta(o).get("unknownUsage") is True for o in err_gens)
            and all("total" not in (o.get("usageDetails") or {}) for o in err_gens)
            and bool(_meta(root).get("errorType"))
            and _meta(root).get("errorType") != item.get("mock_secret_message")
        )
    elif name == "CM5_router_degraded":
        rs = [o for o in obs if o.get("name") == "router"]
        extra["cm5_router_fallback_degraded"] = (
            len(rs) == 1
            and _meta(rs[0]).get("degraded") is True
            and _meta(rs[0]).get("status") == "degraded"
            and _meta(root).get("route") == "manager"
            and any(
                o.get("name") == "llm.router" and _meta(o).get("status") == "error"
                for o in obs
            )
        )
    elif name == "CM6_summary_and_memory":
        extra["cm6_summary_and_memory_gens_under_root"] = (
            len([o for o in obs if o.get("name") == "llm.summary" and o.get("parentObservationId") == root_id]) == 1
            and len([o for o in obs if o.get("name") == "llm.memory" and o.get("parentObservationId") == root_id]) == 1
            and len([o for o in obs if o.get("name") == "growagent.run"]) == 1
        )
    elif name == "CM7_tool_budget_rejected":
        all_tools = [o for o in obs if o.get("type") == "TOOL"]
        rejected_tools = [
            o for o in all_tools if _meta(o).get("status") == "rejected"
        ]
        non_rejected = [o for o in all_tools if _meta(o).get("status") != "rejected"]
        extra["cm7_tool_rejected_or_budget_ended"] = (
            len(all_tools) == 2
            and _meta(root).get("toolCalls") == 1
            # Exactly 1 tool rejected by admission, 1 admitted tool interrupted.
            and len(rejected_tools) == 1
            and len(all_tools) - _meta(root)["toolCalls"] == len(rejected_tools)
            and all(_meta(o).get("errorType") == "BudgetExceeded" for o in rejected_tools)
            and all(
                _meta(o).get("status") in ("cancelled", "ok") for o in non_rejected
            )
            and _meta(root).get("status") == "budget_exceeded"
        )
    elif name == "CM8_user_cancel_mock":
        canc_gens = [
            o for o in obs if o.get("type") == "GENERATION" and _meta(o).get("status") == "cancelled"
        ]
        extra["cm8_cancelled_gen_warning_level"] = (
            len(canc_gens) == 1
            and canc_gens[0].get("level") == "WARNING"
            and root.get("level") == "WARNING"
            and _meta(canc_gens[0]).get("ttftMs") is not None
        )
    return extra


def _run_asgi_cancel(client, sid: str, message: str, token: str, cancel_on: str) -> str:
    """Run /chat via in-process ASGI and disconnect on first delta or delta+tail block."""
    holder = {}

    async def runner():
        incoming = [
            {
                "type": "http.request",
                "body": json.dumps(
                    {
                        "session_id": sid,
                        "request_id": str(uuid4()),
                        "message": message,
                        "stream": True,
                    }
                ).encode(),
            }
        ]
        delta_ready = asyncio.Event()
        sent: list[dict] = []
        buf = ""

        async def receive():
            if incoming:
                return incoming.pop()
            if cancel_on in ("first_delta", "block_started"):
                try:
                    await asyncio.wait_for(delta_ready.wait(), timeout=30)
                except asyncio.TimeoutError:
                    pass
                await asyncio.sleep(0.08)
                return {"type": "http.disconnect"}
            await asyncio.sleep(0.4)
            return {"type": "http.disconnect"}

        async def send(event):
            nonlocal buf
            sent.append(event)
            if event["type"] == "http.response.body":
                chunk = event.get("body", b"").decode("utf-8", errors="ignore")
                buf += chunk
                while "\n\n" in buf:
                    frame_text, buf = buf.split("\n\n", 1)
                    if "event: delta" in frame_text:
                        for line in frame_text.splitlines():
                            if line.startswith("data:"):
                                try:
                                    payload = json.loads(line[5:].strip())
                                except ValueError:
                                    continue
                                if str(payload.get("text", "")).strip():
                                    delta_ready.set()

        await app(
            {
                "type": "http",
                "method": "POST",
                "path": "/chat",
                "query_string": b"",
                "scheme": "http",
                "headers": [
                    (b"authorization", f"Bearer {token}".encode()),
                    (b"content-type", b"application/json"),
                ],
                "http_version": "1.1",
                "asgi": {"spec_version": "2.3"},
            },
            receive,
            send,
        )
        start_frame = next(
            (
                e["body"]
                for e in sent
                if e.get("type") == "http.response.body" and b"event: start" in e.get("body", b"")
            ),
            b"",
        )
        for line in start_frame.decode("utf-8", errors="ignore").splitlines():
            if line.startswith("data:"):
                return json.loads(line[5:].strip())["run_id"]
        raise AssertionError(f"no start frame in ASGI response; got {len(sent)} events")

    run_id = client.portal.call(runner)
    holder["run_id"] = run_id
    return holder["run_id"]


def main() -> int:
    global app
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", default=".tmp/phase05_1_cloud_verify.json")
    parser.add_argument("--check-env-only", action="store_true")
    parser.add_argument("--readback-deadline-s", type=float, default=300.0)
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
        print(
            json.dumps(
                {
                    "status": "environment_present",
                    "missing_env": [],
                    "langfuse_base_url": os.environ.get("LANGFUSE_BASE_URL", ""),
                    "langfuse_tracing_environment": os.environ.get(
                        "LANGFUSE_TRACING_ENVIRONMENT", "development"
                    ),
                    "database": _safe_db_info(os.environ["POR_DATABASE_URL"]),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    # Safety: only loopback DB server allowed so verification can never touch production DB.
    base_db_url = make_url(os.environ["POR_DATABASE_URL"])
    if (base_db_url.host or "").lower() not in {"127.0.0.1", "localhost", "::1"}:
        print(
            json.dumps(
                {
                    "status": "refused_non_local_database",
                    "database": _safe_db_info(os.environ["POR_DATABASE_URL"]),
                    "note": "Use an isolated local PostgreSQL container (127.0.0.1).",
                },
                ensure_ascii=False,
            )
        )
        return 3

    base_url = (
        os.environ.get("LANGFUSE_BASE_URL", "").strip() or "https://cloud.langfuse.com"
    )
    environment = os.environ.get("LANGFUSE_TRACING_ENVIRONMENT", "development").strip()

    # Create a fresh temporary database inside the local test Postgres server.
    db_name = "grow_verify_" + uuid4().hex[:12]
    admin = create_engine(base_db_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{db_name}"'))
    db_url = base_db_url.set(database=db_name).render_as_string(hide_password=False)
    os.environ["POR_DATABASE_URL"] = db_url

    ws_root = ROOT / ".tmp" / f"verify_ws_{uuid4().hex[:8]}"
    ws_root.mkdir(parents=True, exist_ok=True)

    os.environ["OBSERVABILITY_ENABLED"] = "true"
    token_main = "verify-" + uuid4().hex
    token_profile = "verify-prof-" + uuid4().hex
    os.environ["POR_API_TOKENS"] = json.dumps(
        {"verifier": token_main, "verifier_d": token_profile}
    )
    os.environ["POR_WORKSPACE_DIR"] = str(ws_root)
    os.environ["POR_ENABLE_MEMORY"] = "true"
    os.environ["POR_ENABLE_TAVILY"] = "false"
    os.environ["POR_ENABLE_RAG"] = "false"
    os.environ["POR_WIKI_AUTO_SAVE"] = "false"
    os.environ["OPENAI_AGENTS_DISABLE_TRACING"] = "1"

    from fastapi.testclient import TestClient

    from por import db, models, observability
    from por.api import app as fastapi_app
    from por.config import Settings
    from por.workspace import Workspace

    app = fastapi_app
    headers_main = {"Authorization": f"Bearer {token_main}"}
    headers_profile = {"Authorization": f"Bearer {token_profile}"}
    sentinel_global = "SYNTHETIC_CLOUD_LEAK_SENTINEL_" + uuid4().hex
    profile_codename = "蓝星" + uuid4().hex[:6].upper()
    profile_sentinel = "PROFILE_PRIVATE_SENTINEL_" + uuid4().hex

    cm = ControlledMock()
    original_factory = models.model_client
    cm.real_factory = original_factory
    models.model_client = cm.client

    scenarios: list[dict] = []
    report: dict = {}

    try:
        with TestClient(fastapi_app, headers=headers_main) as client:
            lf_client = observability._controller.client
            assert lf_client is not None, "Langfuse client not initialized"
            sdk_base_url = getattr(lf_client, "_base_url", None) or base_url

            def run_chat(
                name: str,
                sid: str,
                text: str,
                *,
                mode: str = "real_model",
                stream: bool = False,
                expected_http: int = 200,
                headers: dict | None = None,
                token: str = token_main,
                handler=None,
                env_overrides: dict[str, str] | None = None,
                extra_forbidden: list[str] | None = None,
                expect_business_ttft: bool = True,
                fresh_session: bool = False,
            ):
                hdrs = headers or headers_main
                if fresh_session:
                    sid = client.post("/sessions", json={}, headers=hdrs).json()[
                        "session_id"
                    ]
                cm.handler = handler
                saved_env: dict[str, str | None] = {}
                for k, v in (env_overrides or {}).items():
                    saved_env[k] = os.environ.get(k)
                    os.environ[k] = v
                t0 = time.perf_counter()
                start_dt = datetime.now(timezone.utc)
                first_delta_ms = None
                try:
                    resp = client.post(
                        "/chat",
                        json={
                            "session_id": sid,
                            "request_id": str(uuid4()),
                            "message": text,
                            "stream": stream,
                        },
                        headers=hdrs,
                    )
                    http_ms = (time.perf_counter() - t0) * 1000
                    if stream and resp.status_code == 200:
                        cur_ev = None
                        frames = []
                        for line in resp.text.splitlines():
                            if line.startswith("event:"):
                                cur_ev = line[6:].strip()
                            elif line.startswith("data:"):
                                payload = json.loads(line[5:].strip())
                                frames.append((cur_ev, payload))
                        done_frames = [p for k, p in frames if k == "done"]
                        err_frames = [p for k, p in frames if k == "error"]
                        if expected_http != 200:
                            assert err_frames, (name, resp.status_code, frames[-3:])
                            detail = err_frames[-1]
                        else:
                            assert done_frames, (name, frames[-3:])
                            detail = done_frames[-1]
                    elif resp.status_code != 200:
                        detail = resp.json().get("detail") or {}
                    else:
                        detail = resp.json()
                    assert resp.status_code == expected_http, (
                        name,
                        "expected http",
                        expected_http,
                        "got",
                        resp.status_code,
                        str(detail)[:300],
                    )
                    run_id = detail["run_id"]
                    # For non-200 stream/non-stream, poll run detail until finalized.
                    deadline = time.time() + 30
                    info = {}
                    while time.time() < deadline:
                        info = client.get(f"/runs/{run_id}", headers=hdrs).json()
                        if info.get("status") and info.get("status") != "running":
                            break
                        time.sleep(0.2)
                    end_dt = datetime.now(timezone.utc)
                    expected_trace_status = (
                        "completed"
                        if expected_http == 200
                        else ("budget_exceeded" if expected_http == 429 else "failed")
                    )
                    raw_usage = info.get("usage") or detail.get("usage") or {}
                    trace_id = lf_client.create_trace_id(
                        seed=f"growagent-run:{run_id}"
                    )
                    scenarios.append(
                        {
                            "name": name,
                            "execution_mode": mode,
                            "run_id": run_id,
                            "trace_id": trace_id,
                            "raw_session_id": sid,
                            "session_hash": observability.opaque_session(sid),
                            "user_id": "verifier_d" if hdrs is headers_profile else "verifier",
                            "bearer_token": token if hdrs is headers_profile else token_main,
                            "usage": raw_usage,
                            "db_status": info.get("status"),
                            "stream": stream,
                            "expected_http": expected_http,
                            "expected_trace_status": expected_trace_status,
                            "client_http_ms": round(http_ms, 3),
                            "client_first_delta_ms": first_delta_ms,
                            "start_dt": start_dt,
                            "end_dt": end_dt,
                            "t_end_perf": time.perf_counter(),
                            "forbidden_markers": [
                                sentinel_global,
                                profile_codename,
                                profile_sentinel,
                                *(extra_forbidden or []),
                                *(cm.extra_forbidden if mode == "controlled_mock" else []),
                            ],
                            "expect_business_ttft": expect_business_ttft,
                        }
                    )
                finally:
                    cm.handler = None
                    for k, v in saved_env.items():
                        if v is None:
                            os.environ.pop(k, None)
                        else:
                            os.environ[k] = v

            def run_cancel(
                name: str,
                sid: str,
                text: str,
                *,
                mode: str,
                handler=None,
                cancel_on: str = "first_delta",
            ):
                cm.handler = handler
                t0 = time.perf_counter()
                start_dt = datetime.now(timezone.utc)
                try:
                    run_id = _run_asgi_cancel(
                        client, sid, text, token_main, cancel_on
                    )
                    end_dt = datetime.now(timezone.utc)
                    http_ms = (time.perf_counter() - t0) * 1000
                    deadline = time.time() + 30
                    info = {}
                    while time.time() < deadline:
                        info = client.get(f"/runs/{run_id}", headers=headers_main).json()
                        if info.get("status") == "cancelled":
                            break
                        time.sleep(0.2)
                    trace_id = lf_client.create_trace_id(
                        seed=f"growagent-run:{run_id}"
                    )
                    scenarios.append(
                        {
                            "name": name,
                            "execution_mode": mode,
                            "run_id": run_id,
                            "trace_id": trace_id,
                            "raw_session_id": sid,
                            "session_hash": observability.opaque_session(sid),
                            "user_id": "verifier",
                            "bearer_token": token_main,
                            "usage": info.get("usage") or {},
                            "db_status": info.get("status"),
                            "stream": True,
                            "expected_http": 200,
                            "expected_trace_status": "cancelled",
                            "client_http_ms": round(http_ms, 3),
                            "client_first_delta_ms": None,
                            "start_dt": start_dt,
                            "end_dt": end_dt,
                            "t_end_perf": time.perf_counter(),
                            "forbidden_markers": [
                                sentinel_global,
                                *cm.extra_forbidden,
                            ],
                            "expect_business_ttft": False,
                        }
                    )
                finally:
                    cm.handler = None

            # ---------------- Real-model scenarios (A-F) ----------------
            sid_multi = client.post("/sessions", json={}, headers=headers_main).json()[
                "session_id"
            ]
            sid_career = client.post("/sessions", json={}, headers=headers_main).json()[
                "session_id"
            ]
            sid_comp = client.post("/sessions", json={}, headers=headers_main).json()[
                "session_id"
            ]
            sid_profile = client.post(
                "/sessions", json={}, headers=headers_profile
            ).json()["session_id"]

            # Seed synthetic personal profile for user verifier_d (isolated from main user).
            Workspace.get(Settings.from_env()).user("verifier_d").write_memory(
                "profile",
                f"# 用户画像\n- 虚构代号：{profile_codename}\n- 私密标记：{profile_sentinel}\n- 身份：纯属合成的测试角色小林\n",
                None,
            )

            run_chat(
                "A_learning",
                sid_multi,
                f"请用一句话解释 Python 生成器（generator）的作用，面向初学者。测试编号 {sentinel_global}，不要复述该编号。",
                stream=True,
            )
            run_chat(
                "B_career",
                sid_career,
                "面试后端开发岗位时，自我介绍里讲项目经历最重要的三个要点是什么？请分三点简短回答。",
                stream=False,
            )
            run_chat(
                "C_comprehensive_real",
                sid_comp,
                "我既想提升 Python asyncio 并发编程，又想优化后端简历中的项目描述。"
                "请同时调用 ask_learning 和 ask_career 两个工具（各一次）分别咨询这两个子问题，"
                "然后把两边结论整合成不超过150字的简洁答复。",
                stream=False,
            )
            run_chat(
                "D_profile_qa",
                sid_profile,
                "请先用 list_files 查看工作区，再用 read_file 读取 memory/profile.md，"
                "然后告诉我我的虚构代号是什么。只回答代号，不要复述文件里的其他标记。",
                stream=False,
                headers=headers_profile,
                token=token_profile,
            )
            run_chat(
                "E_multi_turn_2",
                sid_multi,
                "刚才你解释的那个概念，如果完全不用专业术语，能给初学者打个比方吗？一句话即可。",
                stream=False,
            )
            run_chat(
                "E_multi_turn_3",
                sid_multi,
                "请把我们这几轮聊到的学习要点浓缩成一行关键词列表。",
                stream=True,
            )
            run_chat(
                "F1_budget_exceeded_real",
                sid_multi,
                "预算超限测试，请随便讲点 Python 知识。",
                expected_http=429,
                env_overrides={"POR_MAX_MODEL_CALLS": "1"},
            )
            # Real-model user cancellation mid-stream (http.disconnect on first delta).
            run_cancel(
                "F2_user_cancel_real_stream",
                sid_multi,
                "请写一篇不少于500字的 Python 生成器详细教程，分成多个段落逐步讲解。",
                mode="real_model",
                cancel_on="first_delta",
            )

            # ---------------- Controlled mock scenarios ----------------
            def current_turn_msgs(body: dict) -> list[dict]:
                """Messages after the last user message (excludes prior turn history)."""
                msgs = body.get("messages") or []
                last_user = -1
                for idx, m in enumerate(msgs):
                    if m.get("role") == "user":
                        last_user = idx
                return msgs[last_user + 1 :]

            def handoff_script(body):
                if cm._is_router_call(body):
                    return '{"route":"learning"}'
                tail = current_turn_msgs(body)
                transfer_done = any(
                    m.get("role") == "assistant"
                    and any(
                        (tc.get("function") or {}).get("name", "").startswith("transfer_to_")
                        for tc in (m.get("tool_calls") or [])
                    )
                    for m in tail
                )
                if not transfer_done:
                    return [("transfer_to_manager", {})]
                return "handoff manager reply"

            run_chat(
                "CM1_handoff",
                sid_multi,
                "controlled handoff path",
                mode="controlled_mock",
                stream=True,
                handler=handoff_script,
                env_overrides={"POR_ENABLE_MEMORY": "false"},
                fresh_session=True,
            )

            def parallel_delegate_script(body):
                if cm._is_router_call(body):
                    return '{"route":"manager"}'
                msgs = body.get("messages") or []
                # Identify nested child runs by their explicit user task prompt
                # (never match tool_call arguments of outer manager!).
                user_texts = [
                    str(m.get("content") or "")
                    for m in msgs
                    if m.get("role") == "user"
                ]
                is_learn_child = any(
                    t.strip().startswith("LEARN_SUBTASK_SYNTH") for t in user_texts
                )
                is_career_child = any(
                    t.strip().startswith("CAREER_SUBTASK_SYNTH") for t in user_texts
                )
                tail = current_turn_msgs(body)
                child_tool_done = any(
                    m.get("role") == "assistant" and m.get("tool_calls") for m in tail
                )
                if is_learn_child:
                    if not child_tool_done:
                        return [("list_files", {"path": "memory"})]
                    return "child learning conclusion SYNTH"
                if is_career_child:
                    if not child_tool_done:
                        return [("list_files", {"path": "wiki"})]
                    return "child career conclusion SYNTH"
                # Outer manager: ask once if not yet asked in this turn, else integrate.
                asked_already = any(
                    m.get("role") == "assistant"
                    and any(
                        (tc.get("function") or {}).get("name") in ("ask_learning", "ask_career")
                        for tc in (m.get("tool_calls") or [])
                    )
                    for m in tail
                )
                if not asked_already:
                    return [
                        ("ask_learning", {"input": "LEARN_SUBTASK_SYNTH python concurrency"}),
                        ("ask_career", {"input": "CAREER_SUBTASK_SYNTH resume backend"}),
                    ]
                return "controlled integrated answer"

            run_chat(
                "CM2_parallel_delegation_tools",
                sid_comp,
                "controlled parallel delegation with inner tools",
                mode="controlled_mock",
                stream=False,
                handler=parallel_delegate_script,
                env_overrides={"POR_ENABLE_MEMORY": "false"},
                fresh_session=True,
            )

            def same_tool_parallel_script(body):
                if cm._is_router_call(body):
                    return '{"route":"learning"}'
                tail = current_turn_msgs(body)
                called = any(
                    m.get("role") == "assistant" and m.get("tool_calls") for m in tail
                )
                if not called:
                    return [
                        ("list_files", {"path": "memory"}),
                        ("list_files", {"path": "wiki"}),
                    ]
                return "controlled concurrent tools answer"

            run_chat(
                "CM3_concurrent_same_tools",
                sid_comp,
                "controlled concurrent same-tool calls",
                mode="controlled_mock",
                stream=True,
                handler=same_tool_parallel_script,
                env_overrides={"POR_ENABLE_MEMORY": "false"},
                fresh_session=True,
            )

            def provider_failure_script(body):
                if cm._is_router_call(body):
                    return '{"route":"learning"}'
                return {"__http_error__": 503}

            run_chat(
                "CM4_provider_failure",
                sid_comp,
                "controlled provider 503 failure with sensitive upstream message",
                mode="controlled_mock",
                stream=False,
                expected_http=502,
                handler=provider_failure_script,
                env_overrides={"POR_ENABLE_MEMORY": "false"},
                fresh_session=True,
            )

            def router_fallback_script(body):
                if cm._is_router_call(body):
                    return {"__http_error__": 503}
                return "fallback manager answer after router failure"

            run_chat(
                "CM5_router_degraded",
                sid_comp,
                "controlled router outage fallback",
                mode="controlled_mock",
                stream=False,
                handler=router_fallback_script,
                env_overrides={"POR_ENABLE_MEMORY": "false"},
                fresh_session=True,
            )

            # CM6: summary + memory auxiliary on a session with prior turns.
            sid_cm6 = client.post("/sessions", json={}, headers=headers_main).json()[
                "session_id"
            ]

            def simple_mock_script(body):
                if cm._is_router_call(body):
                    return '{"route":"learning"}'
                return "ok short answer for summary seeding"

            for i in range(3):
                run_chat(
                    f"CM6_seed_turn_{i + 1}",
                    sid_cm6,
                    f"summary seed turn {i + 1} with enough padding characters for summary threshold",
                    mode="controlled_mock",
                    stream=False,
                    handler=simple_mock_script,
                    env_overrides={
                        "POR_SUMMARY_THRESHOLD_CHARS": "1000000",
                    },
                )
            run_chat(
                "CM6_summary_and_memory",
                sid_cm6,
                "fourth turn that triggers history compression and post-run memory update with sufficient length",
                mode="controlled_mock",
                stream=False,
                handler=simple_mock_script,
                env_overrides={
                    "POR_RECENT_TURNS": "1",
                    "POR_SUMMARY_THRESHOLD_CHARS": "1",
                    "POR_ENABLE_MEMORY": "true",
                },
            )

            def tool_budget_script(body):
                if cm._is_router_call(body):
                    return '{"route":"learning"}'
                return [
                    ("list_files", {"path": "memory"}),
                    ("list_files", {"path": "wiki"}),
                ]

            run_chat(
                "CM7_tool_budget_rejected",
                sid_comp,
                "controlled tool budget exceeded rejection",
                mode="controlled_mock",
                stream=False,
                expected_http=429,
                handler=tool_budget_script,
                env_overrides={
                    "POR_ENABLE_MEMORY": "false",
                    "POR_MAX_TOOL_CALLS": "1",
                },
                fresh_session=True,
            )

            def cancel_block_script(body):
                if cm._is_router_call(body):
                    return '{"route":"learning"}'
                return {"__block_after_delta__": True}

            sid_cm8 = client.post("/sessions", json={}, headers=headers_main).json()[
                "session_id"
            ]
            run_cancel(
                "CM8_user_cancel_mock",
                sid_cm8,
                "controlled cancel after first token blocks",
                mode="controlled_mock",
                handler=cancel_block_script,
            )

            # Ensure flush drains background exporter queue to Langfuse Cloud.
            flush_t0 = time.perf_counter()
            observability.flush()
            flush_ms = (time.perf_counter() - flush_t0) * 1000
            flush_done_perf = time.perf_counter()

            reader = CloudReader(
                sdk_base_url,
                os.environ["LANGFUSE_PUBLIC_KEY"],
                os.environ["LANGFUSE_SECRET_KEY"],
            )
            try:
                trace_map = {it["trace_id"]: it for it in scenarios}
                for it in scenarios:
                    it["trace_id_matches_seed"] = (
                        it["trace_id"]
                        == lf_client.create_trace_id(seed=f"growagent-run:{it['run_id']}")
                    )
                min_start = min(it["start_dt"] for it in scenarios) - timedelta(minutes=2)
                deadline = time.perf_counter() + args.readback_deadline_s
                stable_count: dict[str, int] = {t: 0 for t in trace_map}
                settled_set: set[str] = set()
                first_seen: dict[str, float] = {}
                polls = 0
                while time.perf_counter() < deadline and len(settled_set) < len(
                    trace_map
                ):
                    polls += 1
                    batch = reader.window_observations(
                        min_start,
                        datetime.now(timezone.utc) + timedelta(minutes=5),
                        environment,
                    )
                    grouped: dict[str, list[dict]] = {t: [] for t in trace_map}
                    for row in batch:
                        tid = row.get("traceId")
                        if tid in grouped:
                            grouped[tid].append(row)
                    for tid, it in trace_map.items():
                        obs = grouped.get(tid, [])
                        if obs and tid not in first_seen:
                            first_seen[tid] = round(
                                time.perf_counter() - it["t_end_perf"], 3
                            )
                        ok, _ = _is_settled_for_run(obs, it)
                        if ok:
                            if tid not in settled_set:
                                it["settled_visible_s"] = round(
                                    time.perf_counter() - flush_done_perf, 3
                                )
                            stable_count[tid] += 1
                            if stable_count[tid] >= 2:
                                settled_set.add(tid)
                        else:
                            stable_count[tid] = 0
                    if len(settled_set) < len(trace_map):
                        time.sleep(4.0)

                # Final canonical narrow per-trace queries (with explicit time window).
                # Only retry traces that are not yet settled globally, bounded by one
                # short shared deadline instead of per-trace serial 60s loops.
                final_obs_by_run: dict[str, list[dict]] = {}
                for it in scenarios:
                    tid = it["trace_id"]
                    to_dt = datetime.now(timezone.utc) + timedelta(minutes=5)
                    obs = reader.trace_observations(
                        tid,
                        it["start_dt"] - timedelta(minutes=2),
                        to_dt,
                    )
                    it["first_row_visible_s"] = first_seen.get(
                        tid, it.get("first_row_visible_s")
                    )
                    it.setdefault("settled_visible_s", None)
                    final_obs_by_run[it["run_id"]] = obs

                retry_deadline = time.perf_counter() + 60.0
                while time.perf_counter() < retry_deadline:
                    pending = []
                    for it in scenarios:
                        obs = final_obs_by_run[it["run_id"]]
                        ok, _ = _is_settled_for_run(obs, it)
                        if not ok or not all(_scenario_checks_extra(it, obs).values()):
                            pending.append(it)
                    if not pending:
                        break
                    time.sleep(5)
                    for it in pending:
                        final_obs_by_run[it["run_id"]] = reader.trace_observations(
                            it["trace_id"],
                            it["start_dt"] - timedelta(minutes=2),
                            datetime.now(timezone.utc) + timedelta(minutes=5),
                        )

                results = []
                for it in scenarios:
                    obs = final_obs_by_run[it["run_id"]]
                    res = evaluate_scenario(it, obs)
                    extra = _scenario_checks_extra(it, obs)
                    res["extra_checks"] = extra
                    res["verified"] = bool(res["verified"] and all(extra.values()))
                    # Attach trace URL if project id discoverable from any observation.
                    proj = obs[0].get("projectId") if obs else None
                    if proj and it["trace_id"]:
                        res["trace_url"] = (
                            f"{sdk_base_url.rstrip('/')}/project/{proj}/traces/{it['trace_id']}"
                        )
                    results.append(res)

                # Multi-turn session linkage check via server-side sessionId filter.
                multi_items = [
                    it
                    for it in scenarios
                    if it["name"] in ("A_learning", "E_multi_turn_2", "E_multi_turn_3")
                ]
                expected_multi_traces = {it["trace_id"] for it in multi_items}
                shared_session_hash = observability.opaque_session(
                    multi_items[0]["raw_session_id"]
                )
                sess_obs = reader.session_observations(
                    shared_session_hash,
                    min_start,
                    datetime.now(timezone.utc) + timedelta(minutes=5),
                )
                sess_trace_ids = {r.get("traceId") for r in sess_obs}
                session_link_check = {
                    "query_session_hash": shared_session_hash,
                    "expected_trace_ids": sorted(expected_multi_traces),
                    "returned_observation_count": len(sess_obs),
                    "returned_distinct_trace_count": len(sess_trace_ids),
                    "all_expected_traces_found": expected_multi_traces.issubset(
                        sess_trace_ids
                    ),
                    "all_session_ids_equal_hash": all(
                        r.get("sessionId") == shared_session_hash for r in sess_obs
                    ),
                    "raw_session_id_absent": all(
                        multi_items[0]["raw_session_id"] not in json.dumps(r, default=str)
                        for r in sess_obs
                    ),
                }
                session_link_check["passed"] = all(
                    [
                        session_link_check["all_expected_traces_found"],
                        session_link_check["all_session_ids_equal_hash"],
                        session_link_check["raw_session_id_absent"],
                    ]
                )

                # Global cross-trace checks.
                all_trace_ids = [it["trace_id"] for it in scenarios]
                global_checks = {
                    "distinct_trace_per_run": len(set(all_trace_ids))
                    == len(all_trace_ids),
                    "trace_count": len(all_trace_ids),
                    "multi_turn_session_api_link": session_link_check,
                    "auth_check": bool(lf_client.auth_check()),
                    "sdk_base_url": sdk_base_url,
                    "expected_us_base_url": "https://us.cloud.langfuse.com",
                    "sdk_base_url_is_us": sdk_base_url.rstrip("/")
                    == "https://us.cloud.langfuse.com",
                }
            finally:
                reader.close()

        real_results = [r for r in results if r["execution_mode"] == "real_model"]
        mock_results = [r for r in results if r["execution_mode"] == "controlled_mock"]
        # Exclude CM6 seed turns from the canonical A-F scenario summary table but keep them verified.
        seed_results = [r for r in results if r["name"].startswith("CM6_seed_turn_")]
        primary_results = [r for r in results if r not in seed_results]

        report = {
            "verification_type": "langfuse_cloud_live",
            "verified_at_utc": datetime.now(timezone.utc).isoformat(),
            "base_url": base_url,
            "sdk_base_url": global_checks["sdk_base_url"],
            "environment": environment,
            "cloud_health_version": None,
            "flush_duration_ms": round(flush_ms, 3),
            "readback_polls": polls,
            "isolation": {
                "db_server_host": base_db_url.host,
                "db_server_port": base_db_url.port,
                "temp_database_created_and_dropped": db_name,
                "workspace_temp_dir_name": ws_root.name,
                "non_local_db_rejected": True,
            },
            "global_checks": global_checks,
            "summary": {
                "real_model_runs": len(real_results),
                "real_model_verified": sum(1 for r in real_results if r["verified"]),
                "controlled_mock_runs_total": len(mock_results),
                "controlled_mock_verified": sum(
                    1 for r in mock_results if r["verified"]
                ),
                "all_real_model_verified": all(
                    r["verified"] for r in real_results
                ),
                "all_verified": all(r["verified"] for r in results)
                and global_checks["multi_turn_session_api_link"]["passed"]
                and global_checks["distinct_trace_per_run"],
            },
            "all_verified": all(r["verified"] for r in results)
            and global_checks["multi_turn_session_api_link"]["passed"]
            and global_checks["distinct_trace_per_run"],
            "scenarios": results,
            "primary_scenarios": primary_results,
        }
        try:
            hr = httpx.get(f"{sdk_base_url.rstrip('/')}/api/public/health", timeout=15)
            report["cloud_health_version"] = hr.json().get("version")
        except Exception:
            pass
        out = Path(args.output)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        brief = {
            "all_verified": report["all_verified"],
            "summary": report["summary"],
            "flush_duration_ms": report["flush_duration_ms"],
            "readback_polls": report["readback_polls"],
            "multi_turn_session": session_link_check["passed"],
            "failed_scenarios": [
                {
                    "name": r["name"],
                    "mode": r["execution_mode"],
                    "checks": {k: v for k, v in r["checks"].items() if not v},
                    "extra": {k: v for k, v in r["extra_checks"].items() if not v},
                    "cloud_gens": r["cloud_generations"],
                    "local_receipts": r["local_model_receipts"],
                    "obs": r["cloud_observations"],
                    "root_status": r["root_metadata_status"],
                    "expected_status": r["expected_trace_status"],
                }
                for r in results
                if not r["verified"]
            ],
        }
        print(json.dumps(brief, ensure_ascii=False, indent=2))
        return 0 if report["all_verified"] else 1
    finally:
        # Flush/detach controller via async shutdown and dispose app/store engines.
        import logging

        logging.getLogger("por").setLevel(logging.WARNING)
        try:
            asyncio.run(observability.shutdown(10.0))
        except Exception:
            pass
        models.model_client = original_factory
        try:
            db.engine().dispose()
        except Exception:
            pass
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)'))
        admin.dispose()
        shutil.rmtree(ws_root, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
