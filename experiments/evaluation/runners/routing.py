"""Routing strategy evaluation: Manager+Agent-as-Tool (A), Manager+Handoff (B), Router (C)."""

from __future__ import annotations

import time
from pathlib import Path

from agents import Model

from experiments.evaluation import common
from experiments.evaluation.metrics.text import fact_score, forbidden_hits
from experiments.evaluation.runners import app as harness

INITIAL_MEMORY = {
    "profile": "# 用户画像\n\n- 统计学专业大三学生，正在准备数据分析实习。\n- 熟悉 SQL 与 Python，喜欢用篮球比赛举例。\n",
    "progress": "# 学习与项目进展\n\n- 正在学习数据仓库与机器学习基础。\n- 正在准备 PulseFlow 项目复盘。\n",
}
STRATEGIES = {"A": "manager_as_tool", "B": "manager_handoff", "C": "router_direct"}
FORCE_DELEGATE = {"value": None}


class FirstCallToolRequired(Model):
    """Experiment adapter: force the manager's first model call to use one tool.

    This makes A/B faithfully exercise the single-specialty delegation path
    (Agent-as-Tool or Handoff) instead of silently answering in the manager.
    """

    def __init__(self, inner, tool_name: str):
        self.inner = inner
        self.tool_name = tool_name

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def get_retry_advice(self, request):
        return self.inner.get_retry_advice(request)

    async def close(self):
        return await self.inner.close()

    async def _cleanup_on_run_end(self, owner):
        return await self.inner._cleanup_on_run_end(owner)

    @staticmethod
    def _is_first(input_value) -> bool:
        if isinstance(input_value, str):
            return True
        for item in input_value or []:
            if not isinstance(item, dict):
                continue
            if item.get("type") in (
                "function_call_output",
                "computer_call_output",
                "local_shell_call_output",
            ):
                return False
            if item.get("role") in ("tool", "function"):
                return False
        return True

    def _choice(self):
        return self.tool_name

    async def get_response(self, *args, **kwargs):
        import dataclasses

        args_list = list(args)
        if len(args_list) >= 3:
            if self._is_first(args_list[1]):
                args_list[2] = dataclasses.replace(
                    args_list[2], tool_choice=self._choice()
                )
        elif "input" in kwargs and "model_settings" in kwargs:
            if self._is_first(kwargs["input"]):
                kwargs["model_settings"] = dataclasses.replace(
                    kwargs["model_settings"], tool_choice=self._choice()
                )
        return await self.inner.get_response(*args_list, **kwargs)

    async def stream_response(self, *args, **kwargs):
        import dataclasses

        args_list = list(args)
        if len(args_list) >= 3:
            if self._is_first(args_list[1]):
                args_list[2] = dataclasses.replace(
                    args_list[2], tool_choice=self._choice()
                )
        elif "input" in kwargs and "model_settings" in kwargs:
            if self._is_first(kwargs["input"]):
                kwargs["model_settings"] = dataclasses.replace(
                    kwargs["model_settings"], tool_choice=self._choice()
                )
        async for event in self.inner.stream_response(*args_list, **kwargs):
            yield event


def _prepare(strategy: str):
    import por.chat as chat

    if strategy == "C":
        return
    original = chat.business_agents

    async def forced_manager(*_args, **_kwargs):
        return "manager"

    def patched(client, run, mcp):
        agents = original(client, run, mcp)
        manager = agents["manager"]
        target = FORCE_DELEGATE["value"]
        if strategy == "A":
            manager.handoffs = []
            if target:
                manager.model = FirstCallToolRequired(manager.model, f"ask_{target}")
                manager.instructions = (
                    manager.instructions
                    + "\n【实验配置】单一专业任务必须调用对应的 ask_learning 或 ask_career 工具委派，"
                    "不要自行直接作答。"
                )
        elif strategy == "B":
            manager.tools = [
                tool
                for tool in manager.tools
                if getattr(tool, "name", "") not in ("ask_learning", "ask_career")
            ]
            if target:
                manager.model = FirstCallToolRequired(manager.model, f"transfer_to_{target}")
                manager.instructions = (
                    manager.instructions
                    + "\n【实验配置】单一专业任务必须通过 handoff 转交给对应的专业 Agent，不要自行直接作答。"
                )
        return agents

    chat.classify = forced_manager
    chat.business_agents = patched


def _route_outcome(strategy: str, task: dict, actual_route: str, final_agent: str, specialists: set[str]) -> dict:
    expected = task["expected_route"]
    expected_specialists = set(task.get("expected_specialists") or [])
    if strategy == "C":
        correct = actual_route == expected
        if expected in ("learning", "career"):
            correct = correct and (final_agent == expected or expected in specialists)
        elif expected == "manager" and task.get("task_set") == "composite":
            correct = correct and expected_specialists <= specialists and final_agent == "manager"
        return {"route_correct": bool(correct), "route_note": f"router={actual_route}, expected={expected}"}
    if expected == "manager":
        correct = True
    else:
        correct = expected in specialists and (expected_specialists <= specialists if expected_specialists else True)
    return {
        "route_correct": bool(correct),
        "route_note": f"manager_entry, specialists={sorted(specialists)}, expected={sorted(expected_specialists)}",
    }


def _summarize(records: list[dict]) -> dict:
    by_set: dict[str, list[dict]] = {}
    for record in records:
        by_set.setdefault(record["config"]["task_set"], []).append(record)
    def total(row: dict, key: str) -> int:
        return int(row.get("tokens", {}).get("total", {}).get(key, 0) or 0)

    def bucket(row: dict, name: str) -> int:
        return int(
            row.get("tokens", {}).get("buckets", {}).get(name, {}).get("total_tokens", 0) or 0
        )

    summary = {}
    for task_set, rows in by_set.items():
        ok_rows = [row for row in rows if row["status"] == "completed"]
        summary[task_set] = {
            "runs": len(rows),
            "completed_runs": len(ok_rows),
            "failed_runs": len(rows) - len(ok_rows),
            "routing_accuracy": common.mean([row.get("metrics", {}).get("route_correct") for row in rows]),
            "task_completion_rate": common.mean([row.get("metrics", {}).get("completion") for row in rows]),
            "dual_delegation_rate": common.mean(
                [row.get("metrics", {}).get("dual_delegation") for row in rows]
            ),
            "evidence_used_rate": common.mean(
                [
                    row.get("metrics", {}).get("evidence_used")
                    for row in rows
                    if row["config"].get("requires_docs")
                ]
            ),
            "model_calls_mean": round(common.mean([total(row, "model_calls") for row in rows]) or 0, 3),
            "business_calls_mean": round(
                common.mean(
                    [
                        row.get("tokens", {}).get("buckets", {}).get("business", {}).get("calls", 0)
                        for row in rows
                    ]
                )
                or 0,
                3,
            ),
            "router_calls_mean": round(
                common.mean(
                    [
                        row.get("tokens", {}).get("buckets", {}).get("router", {}).get("calls", 0)
                        for row in rows
                    ]
                )
                or 0,
                3,
            ),
            "memory_calls_mean": round(
                common.mean(
                    [
                        row.get("tokens", {}).get("buckets", {}).get("memory", {}).get("calls", 0)
                        for row in rows
                    ]
                )
                or 0,
                3,
            ),
            "tool_calls_mean": round(common.mean([row.get("metrics", {}).get("tool_call_count", 0) for row in rows]) or 0, 3),
            "handoff_mean": round(common.mean([row.get("metrics", {}).get("handoff_count", 0) for row in rows]) or 0, 3),
            "agent_as_tool_mean": round(
                common.mean([row.get("metrics", {}).get("agent_as_tool_calls", 0) for row in rows]) or 0, 3
            ),
            "router_tokens_total": sum(bucket(row, "router") for row in rows),
            "router_cost_cny": round(sum(row.get("cost", {}).get("buckets", {}).get("router", 0.0) for row in rows), 6),
            "total_tokens": sum(total(row, "total_tokens") for row in rows),
            "business_tokens": sum(bucket(row, "business") for row in rows),
            "router_tokens": sum(bucket(row, "router") for row in rows),
            "memory_tokens": sum(bucket(row, "memory") for row in rows),
            "cached_tokens": sum(total(row, "cached_tokens") for row in rows),
            "cost_cny": round(sum(row.get("cost", {}).get("cnfyuan", 0.0) for row in rows), 6),
            "response_ms": common.latency_stats([row.get("latency", {}).get("response_ms", 0) for row in rows]),
            "full_ms": common.latency_stats([row.get("latency", {}).get("full_ms", 0) for row in rows]),
        }
    return summary


def run(args) -> int:
    strategy = args.strategy.upper()
    if strategy not in STRATEGIES:
        raise SystemExit(f"Unknown routing strategy {args.strategy}; choose A/B/C.")
    dataset, tasks = common.load_dataset(common.dataset_dir("routing", args.dataset))
    model_id = args.model
    output = Path(args.output) if args.output else common.RESULTS / "routing" / strategy
    output.mkdir(parents=True, exist_ok=True)
    (output / "records.jsonl").unlink(missing_ok=True)
    database_url = (
        args.database_url
        or "postgresql+psycopg://por:por-local-dev@127.0.0.1:55493/grow_phase04_routing"
    )
    workspace = common.ROOT / ".tmp" / "phase04" / "routing" / strategy / "workspace"
    user = getattr(args, "user", None) or f"route_{strategy.lower()}"
    env = {
        **harness.DEFAULT_ENV,
        "POR_ENABLE_MEMORY": "true",
        "POR_ENABLE_RAG": "true",
        "POR_WIKI_AUTO_SAVE": "false",
        "POR_L1_ENABLED": "true",
        "POR_MODEL": model_id,
        "POR_ROUTER_MODEL": args.router_model,
        "POR_SUMMARY_MODEL": args.summary_model,
        "POR_MEMORY_MODEL": args.memory_model,
        "POR_RAG_COLLECTION": f"grow_knowledge_phase04_routing_{strategy.lower()}",
    }
    experiment = common.experiment_id("routing", strategy)
    commit = common.git_commit()
    started_at = common.now()
    records = []
    selected = [
        task
        for task in tasks
        if not (strategy in ("A", "B") and task["task_set"] == "composite")
    ]
    if args.limit:
        selected = selected[: args.limit]
    if getattr(args, "samples", None):
        ids = {item.strip() for item in args.samples.split(",") if item.strip()}
        selected = [task for task in selected if task["id"] in ids]
    with harness.experiment_app(
        user=user,
        env=env,
        database_url=database_url,
        workspace_dir=workspace,
        prepare=lambda: _prepare(strategy),
    ) as handle:
        uploaded = harness.upload_fixtures(handle, Path(dataset["_directory"]), dataset.get("fixtures", []))
        for task in selected:
            harness.reset_workspace(handle, initial_memory=INITIAL_MEMORY, wiki_auto_save=False)
            session_id = handle.create_session()
            if task.get("history"):
                handle.seed_session(session_id, task["history"], summary="", boundary=0)
            FORCE_DELEGATE["value"] = (
                task["expected_route"]
                if strategy in ("A", "B")
                and task["expected_route"] in ("learning", "career")
                and task["task_set"] != "composite"
                else None
            )
            record = common.new_record(
                experiment_id=experiment,
                module="routing",
                strategy=strategy,
                dataset_version=dataset["version"],
                dataset_fingerprint_value=dataset.get("_actual_fingerprint", ""),
                sample_id=task["id"],
                model_id=model_id,
                config={
                    "strategy": STRATEGIES[strategy],
                    "task_set": task["task_set"],
                    "category": task["category"],
                    "expected_route": task["expected_route"],
                    "expected_specialists": task.get("expected_specialists", []),
                    "requires_docs": bool(task.get("requires_docs")),
                    "router_model": args.router_model,
                    "summary_model": args.summary_model,
                    "memory_model": args.memory_model,
                    "recent_turns": 4,
                    "summary_threshold_chars": 12000,
                    "wiki_auto_save": False,
                    "has_history": bool(task.get("history")),
                },
                commit=commit,
            )
            response = None
            attempts = 0
            for attempt in range(2):
                attempts = attempt + 1
                response = handle.chat(session_id, task["message"])
                if response["ok"] or response["status"] not in (429, 502, 503):
                    break
                time.sleep(3)
            record["attempts"] = attempts
            record["session_id"] = session_id
            if not response["ok"]:
                record["status"] = "failed"
                record["error"] = response.get("error")
                record["failure_reason"] = "execution_error"
                record["latency"] = {"wall_ms": response.get("wall_ms", 0)}
                record["metrics"] = {"completion": False, "route_correct": False}
                records.append(record)
                common.append_record(output, record)
                print(f"[{strategy}] {task['id']} FAILED {str(response.get('error'))[:200]}", flush=True)
                continue
            result = response["result"]
            answer = result.get("answer") or ""
            tokens, cost, latency = harness.usage_and_latency(result, response["wall_ms"], model_id)
            tool_calls = response["tool_calls"]
            agent_events = response.get("agent_events", [])
            tool_names = [item.get("name", "") for item in tool_calls]
            handoffs = [event for event in agent_events if event.get("previous")]
            specialists = set()
            for name in tool_names:
                if name.startswith("ask_"):
                    specialists.add(name[4:])
            for event in agent_events:
                if event.get("agent") in ("learning", "career"):
                    specialists.add(event["agent"])
            if result.get("agent") in ("learning", "career"):
                specialists.add(result["agent"])
            actual_route = result.get("route") or ("manager" if strategy in ("A", "B") else "unknown")
            route_info = _route_outcome(strategy, task, actual_route, result.get("agent", ""), specialists)
            score = fact_score(answer, task.get("completion_criteria") or [])
            forbidden = forbidden_hits(answer, task.get("forbidden") or [])
            completion = bool(answer.strip()) if not (task.get("completion_criteria") or []) else bool(score["all_hit"])
            if forbidden:
                completion = False
            evidence_used = any(name in ("search_knowledge", "read_document") for name in tool_names)
            agent_as_tool_calls = sum(1 for name in tool_names if name.startswith("ask_"))
            dual_expected = task["task_set"] == "composite"
            dual = (
                {"learning", "career"} <= specialists
                if dual_expected
                else None
            )
            metrics = {
                **route_info,
                "actual_route": actual_route,
                "final_agent": result.get("agent"),
                "specialists_used": sorted(specialists),
                "router_called": tokens["buckets"]["router"]["calls"] > 0,
                "handoff_count": len(handoffs),
                "handoff_targets": [event.get("agent") for event in handoffs],
                "agent_as_tool_calls": agent_as_tool_calls,
                "tool_call_count": len(tool_calls),
                "tool_names": tool_names,
                "evidence_used": evidence_used,
                "requires_docs": bool(task.get("requires_docs")),
                "tool_policy_ok": True if not task.get("requires_docs") else evidence_used,
                "dual_delegation": dual,
                "fact_score": score,
                "forbidden_hits": forbidden,
                "completion": completion,
            }
            record.update(
                status="completed",
                answer=answer,
                tool_calls=[
                    {
                        "agent": item.get("agent"),
                        "name": item.get("name"),
                        "status": item.get("status"),
                        "call_id": item.get("call_id"),
                    }
                    for item in tool_calls
                ],
                usage=result.get("usage", {}),
                tokens=tokens,
                cost=cost,
                latency=latency,
                metrics=metrics,
                failure_reason=(
                    None
                    if completion and route_info["route_correct"]
                    else "routing_error"
                    if not route_info["route_correct"]
                    else "task_incomplete"
                ),
            )
            records.append(record)
            common.append_record(output, record)
            print(
                f"[{strategy}] {task['id']} route_ok={route_info['route_correct']} "
                f"completion={completion} agent={result.get('agent')} "
                f"tokens={tokens['total']['total_tokens']} "
                f"tools={tool_names} latency={latency['response_ms']}ms",
                flush=True,
            )
    summary = _summarize(records)
    manifest = {
        "experiment_id": experiment,
        "module": "routing",
        "strategy": strategy,
        "strategy_definition": STRATEGIES[strategy],
        "dataset_name": dataset["name"],
        "dataset_version": dataset["version"],
        "dataset_fingerprint": dataset.get("_actual_fingerprint"),
        "model_id": model_id,
        "router_model": args.router_model,
        "summary_model": args.summary_model,
        "memory_model": args.memory_model,
        "git_commit": commit,
        "started_at": started_at,
        "finished_at": common.now(),
        "price_table": common.PRICES,
        "price_note": common.PRICE_NOTE,
        "config": {
            "database_url": database_url,
            "workspace": str(workspace),
            "user": user,
            "collection": env["POR_RAG_COLLECTION"],
            "forced_manager_entry": strategy in ("A", "B"),
            "composite_runs": strategy == "C",
            "limit": args.limit,
        },
        "documents": uploaded,
        "runs": len(records),
        "summary": summary,
    }
    common.write_experiment(output, manifest, records)
    print(f"routing strategy {strategy}: {len(records)} runs -> {output}")
    return 0
