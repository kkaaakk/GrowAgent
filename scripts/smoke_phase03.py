"""Real-model Phase 03 acceptance: personal RAG, Wiki distillation and isolation.

This script talks to the ASGI app with a real model provider, PostgreSQL and
Milvus. It uploads a subset of the synthetic personal dataset, runs the five
acceptance scenarios (learning, career, manager delegation, cross-session
reuse/correction, user control/isolation), and stores the full event log under
``.tmp/phase03/smoke``.

Prepare an empty database and the RAG environment first:

    uv sync --locked --group rag
    docker compose -f experiments/rag/milvus.compose.yaml up -d
    set POR_DATABASE_URL=postgresql+psycopg://por:por-local-dev@127.0.0.1:55493/grow_phase03_accept
    uv run --group rag python scripts/smoke_phase03.py
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data" / "growagent" / "documents"
OUTPUT = ROOT / ".tmp" / "phase03" / "smoke"


def parse_frames(response):
    assert response.status_code == 200, response.text
    frames = []
    for block in response.text.strip().split("\n\n"):
        lines = block.splitlines()
        event = next(line[7:] for line in lines if line.startswith("event: "))
        data = next(line[6:] for line in lines if line.startswith("data: "))
        frames.append((event, json.loads(data)))
    return frames


def tool_events(frames):
    return [
        data
        for event, data in frames
        if event == "tool" and data.get("status") in ("returned", "failed")
    ]


def main() -> int:
    owner = "smoke_alice_" + uuid4().hex[:8]
    other = "smoke_bob_" + uuid4().hex[:8]
    token, other_token = uuid4().hex, uuid4().hex
    database = os.environ.get("POR_DATABASE_URL", "").strip()
    if not database:
        print("Set POR_DATABASE_URL to an empty acceptance database.")
        return 2
    root = ROOT / ".tmp" / "phase03" / ("smoke-" + uuid4().hex[:8])
    shutil.rmtree(root, ignore_errors=True)
    OUTPUT.mkdir(parents=True, exist_ok=True)
    os.environ.update(
        POR_API_TOKENS=json.dumps({owner: token, other: other_token}),
        POR_WORKSPACE_DIR=str(root / "workspace"),
        POR_ENABLE_MEMORY="true",
        POR_ENABLE_TAVILY="false",
        POR_RECENT_TURNS="2",
        POR_SUMMARY_THRESHOLD_CHARS="12000",
        POR_ENABLE_RAG="true",
    )
    alice = {"Authorization": "Bearer " + token}
    bob = {"Authorization": "Bearer " + other_token}

    from fastapi.testclient import TestClient

    from por.api import app
    from por.config import Settings
    from por.workspace import Workspace

    log = {"owner": owner, "other": other, "workspace": str(root / "workspace"), "runs": []}
    settings = Settings.from_env()

    def space(user=owner):
        return Workspace.get(settings).user(user)

    with TestClient(app, headers=alice, raise_server_exceptions=False) as client:

        def upload(user, headers, relative, title):
            path = DATA / relative
            with path.open("rb") as stream:
                response = client.post(
                    "/knowledge/documents",
                    data={"title": title},
                    files={"file": (path.name, stream.read())},
                    headers=headers,
                )
            assert response.status_code in (200, 201), response.text
            document = response.json()["document"]
            print(
                f"upload {user} {relative} status={document['processing_status']} "
                f"chunks={document['chunk_count']}",
                flush=True,
            )
            log.setdefault("documents", []).append(
                {
                    "user": user,
                    "path": relative,
                    "document_id": document["document_id"],
                    "status": document["processing_status"],
                    "chunks": document["chunk_count"],
                    "error": document["processing_error"],
                }
            )
            return document

        def new_session(headers, name):
            response = client.post("/sessions", headers=headers)
            assert response.status_code == 201, response.text
            sid = response.json()["session_id"]
            log.setdefault("sessions", {})[name] = sid
            return sid

        def chat(sid, headers, message, name):
            response = client.post(
                "/chat",
                json={
                    "session_id": sid,
                    "request_id": str(uuid4()),
                    "message": message,
                    "stream": True,
                },
                headers=headers,
            )
            frames = parse_frames(response)
            assert frames[-1][0] in ("done", "error"), frames[-1]
            if frames[-1][0] == "error":
                raise AssertionError(f"run failed: {frames[-1][1]}")
            result = frames[-1][1]
            assert result["status"] == "completed", result
            entry = {
                "name": name,
                "run_id": result["run_id"],
                "session_id": sid,
                "route": result["route"],
                "agent": result["agent"],
                "answer": result["answer"],
                "usage": result["usage"],
                "events": [
                    data for event, data in frames if event in ("agent", "tool")
                ],
            }
            log["runs"].append(entry)
            print(
                f"[{name}] route={result['route']} agent={result['agent']} "
                f"tools={[event.get('name') for event in tool_events(frames)]}",
                flush=True,
            )
            print(result["answer"][:600].replace("\n", " "), flush=True)
            return result, frames

        def names(frames):
            return [event.get("name") for event in tool_events(frames)]

        def page_paths(user=None):
            user = user or owner
            paths = []
            for path in (space(user).root / "wiki").rglob("*.md"):
                if path.name == "index.md":
                    continue
                paths.append(path.relative_to(space(user).root / "wiki").as_posix())
            return paths

        # Upload a representative subset for both users.
        upload(
            owner,
            alice,
            "alice/PulseFlow项目设计.md",
            "PulseFlow 核心设计",
        )
        upload(
            owner,
            alice,
            "alice/数据分析实习简历.pdf",
            "数据分析实习简历",
        )
        upload(
            owner,
            alice,
            "alice/机器学习课程笔记.md",
            "机器学习课程笔记",
        )
        upload(
            other,
            bob,
            "bob/产品经理求职笔记.md",
            "产品经理求职笔记",
        )
        upload(
            other,
            bob,
            "bob/模拟简历_产品实习.pdf",
            "模拟简历_产品实习",
        )

        # Scenario A: learning retrieval + explicit Wiki save.
        sid = new_session(alice, "alice_learning")
        result_a, frames_a = chat(
            sid,
            alice,
            "根据我上传的《PulseFlow项目设计》，事件幂等是怎么实现的？"
            "必须先调用 search_knowledge 检索个人资料，回答中给出文档名和章节。",
            "A-learning-retrieval",
        )
        assert "search_knowledge" in names(frames_a), names(frames_a)
        assert "MySQL" in result_a["answer"] and "唯一键" in result_a["answer"]
        assert "PulseFlow" in result_a["answer"]
        chat(
            sid,
            alice,
            "请把上面关于 PulseFlow 幂等方案的学习总结保存成 Wiki 页面，"
            "路径必须是 wiki/learning/pulseflow-idempotency.md，"
            "包含“已确认方案”和“待验证事项”。",
            "A-wiki-save",
        )
        _, frames_save = chat(
            sid,
            alice,
            "请读取 wiki/learning/pulseflow-idempotency.md，确认页面已经保存。",
            "A-wiki-verify",
        )
        assert "write_file" in names(frames_save) or (
            space().root / "wiki" / "learning" / "pulseflow-idempotency.md"
        ).exists()
        assert "learning/pulseflow-idempotency.md" in page_paths()

        # Scenario B: career resume analysis + distillation.
        sid = new_session(alice, "alice_career")
        result_b, frames_b = chat(
            sid,
            alice,
            "根据我上传的数据分析实习简历，分析我与数据分析实习岗位的差距，"
            "给出 3 条改进建议。必须检索个人资料，并说明简历中的项目来源。",
            "B-career-retrieval",
        )
        assert {"search_knowledge", "read_document"} & set(names(frames_b)), names(frames_b)
        assert "PulseFlow" in result_b["answer"] or "报表" in result_b["answer"]
        chat(
            sid,
            alice,
            "请把这份能力差距分析沉淀到 Wiki，路径 wiki/career/data-analysis-gap.md。",
            "B-wiki-save",
        )
        assert "career/data-analysis-gap.md" in page_paths()

        # Scenario C: manager delegates both specialties; only the manager writes.
        sid = new_session(alice, "alice_manager")
        result_c, frames_c = chat(
            sid,
            alice,
            "这是一个同时涉及学习和职业的复合任务，请走 Manager 委派："
            "第一，根据我的机器学习课程笔记制定一个 Kafka 幂等学习计划；"
            "第二，根据我的简历给出数据分析实习求职建议。"
            "必须先分别调用 ask_learning 和 ask_career 各一次，再整合，"
            "最后把综合结论保存到 Wiki，路径 wiki/projects/kafka-idempotency-plan.md。",
            "C-manager",
        )
        components = {
            row["component"]
            for row in result_c["usage"]["receipts"]
            if row["status"] == "returned"
        }
        assert {"ask_learning", "ask_career"} <= components, components
        writers = {
            event["agent"]
            for event in tool_events(frames_c)
            if event.get("name") in ("write_file", "edit_file")
        }
        assert writers == {"manager"}, writers
        assert "projects/kafka-idempotency-plan.md" in page_paths()

        # Scenario D: cross-session reuse then correction of the same page.
        sid = new_session(alice, "alice_cross_session")
        result_d, frames_d = chat(
            sid,
            alice,
            "请读取 wiki/learning/pulseflow-idempotency.md，告诉我上次确定的幂等方案是什么。",
            "D-cross-session-read",
        )
        assert {"search_files", "read_file"} & set(names(frames_d)), names(frames_d)
        assert "MySQL" in result_d["answer"] and "唯一键" in result_d["answer"]
        chat(
            sid,
            alice,
            "更正：幂等方案改为 Redis SETNX 去重，请更新原页面，"
            "不要新建重复页面，并保留原有来源。",
            "D-cross-session-update",
        )
        page = (space().root / "wiki" / "learning" / "pulseflow-idempotency.md").read_text(
            encoding="utf8"
        )
        assert "Redis SETNX" in page
        assert page.count("created_at:") == 1
        pulse_pages = [
            path for path in page_paths() if "pulseflow" in path.lower()
        ]
        assert len(pulse_pages) == 1, pulse_pages

        # Scenario E: isolation, disabled auto-save and explicit save / delete.
        sid = new_session(bob, "bob_isolation")
        result_e, _ = chat(
            sid,
            bob,
            "PulseFlow 项目用什么方案保证事件幂等入库？请检索我的个人资料后回答。",
            "E-isolation",
        )
        assert "PulseFlow项目设计" not in result_e["answer"]
        assert "MySQL 唯一键和本地事务" not in result_e["answer"]
        assert any(
            word in result_e["answer"]
            for word in ("未检索到", "没有", "未找到", "不存在")
        )

        before = len(page_paths())
        off = client.put("/wiki/settings", json={"auto_save": False}, headers=alice)
        assert off.status_code == 200 and off.json()["wiki_auto_save"] is False
        chat(
            new_session(alice, "alice_control"),
            alice,
            "请系统总结 Kafka 幂等入库的三种方案，形成学习总结。",
            "E-auto-save-disabled",
        )
        assert len(page_paths()) == before, page_paths()
        assert client.get("/wiki/settings", headers=alice).json()["wiki_auto_save"] is False
        chat(
            new_session(alice, "alice_explicit"),
            alice,
            "请把刚才的 Kafka 幂等学习总结保存到 wiki/learning/kafka-idempotency.md。",
            "E-explicit-save",
        )
        assert len(page_paths()) == before + 1, page_paths()

        target = "learning/kafka-idempotency.md"
        read = client.get(f"/wiki/pages/{target}", headers=alice)
        assert read.status_code == 200, read.text
        deleted = client.delete(
            f"/wiki/pages/{target}",
            params={"version": read.json()["version"]},
            headers=alice,
        )
        assert deleted.status_code == 200, deleted.text
        assert target not in page_paths()
        index = client.get("/wiki/index", headers=alice).json()["content"]
        assert target not in index

        # Scenario F/G/H: default auto-distillation must distinguish reusable
        # outcomes from ordinary Q&A and unconfirmed candidates.
        assert client.put(
            "/wiki/settings", json={"auto_save": True}, headers=alice
        ).status_code == 200
        before = len(page_paths())
        baseline = page_paths()
        chat(
            new_session(alice, "alice_concept"),
            alice,
            "什么是条件概率？请用一句话解释。",
            "F-ordinary-concept",
        )
        assert len(page_paths()) == before, page_paths()

        chat(
            new_session(alice, "alice_auto_wiki"),
            alice,
            "我们确定一下：PulseFlow 的缓存一致性最终采用 Cache Aside 加延迟双删，"
            "请整理这个已确认的技术决策。",
            "G-auto-distill-decision",
        )
        after = page_paths()
        created = [path for path in after if path not in baseline]
        assert created, f"auto distillation created no page: {after}"
        assert any("cache" in path.lower() or "pulseflow" in path.lower() for path in created)

        count = len(after)
        chat(
            new_session(alice, "alice_candidate"),
            alice,
            "我还在考虑是否用 Redis SETNX 做幂等，这只是候选方案，尚未确认，请分析利弊。",
            "H-candidate",
        )
        assert len(page_paths()) == count, page_paths()

    log["wiki_pages"] = page_paths()
    path = OUTPUT / "smoke.json"
    path.write_text(
        json.dumps(log, ensure_ascii=False, indent=2, default=str), encoding="utf8"
    )
    print(f"acceptance log: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
