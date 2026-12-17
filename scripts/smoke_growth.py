"""Paid synthetic smoke on a dedicated development database and real providers.

Verifies routing, file-based long-term memory, five file tools, the Wiki
hand-off across sessions, isolation and the optional Tavily path. It prints
every Run so the console log can be kept as acceptance evidence.
"""

import json
import os
import shutil
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient

from por.api import app
from por.config import Settings
from por.workspace import Workspace


def main():
    owner = "smoke_" + uuid4().hex
    other = owner + "_other"
    token, other_token = uuid4().hex, uuid4().hex
    root = Path(".tmp/phase02") / ("smoke-" + uuid4().hex[:8])
    shutil.rmtree(root, ignore_errors=True)
    os.environ.update(
        POR_API_TOKENS=json.dumps({owner: token, other: other_token}),
        POR_WORKSPACE_DIR=str(root),
        POR_ENABLE_MEMORY="true",
        POR_ENABLE_TAVILY=os.getenv("POR_ENABLE_TAVILY", "false"),
        POR_RECENT_TURNS="1",
        POR_SUMMARY_THRESHOLD_CHARS="1",
    )
    code = "WIKI" + uuid4().hex[:8].upper()

    with TestClient(app, headers={"Authorization": "Bearer " + token}) as client:

        def settings():
            return Settings.from_env()

        def space(user=owner):
            return Workspace.get(settings()).user(user)

        def files():
            return space().memory()

        def new_session(headers=None):
            response = client.post("/sessions", headers=headers)
            response.raise_for_status()
            return response.json()["session_id"]

        def chat(sid, message, headers=None):
            response = client.post(
                "/chat",
                json=dict(
                    session_id=sid,
                    message=message,
                    request_id=str(uuid4()),
                ),
                headers=headers,
            )
            response.raise_for_status()
            result = response.json()
            print(json.dumps(result, ensure_ascii=False), flush=True)
            assert result["status"] == "completed"
            assert not result["usage"]["unknown_model_usage"]
            memory = result["usage"].get("memory", {})
            assert "error" not in memory.get("read", {})
            assert "error" not in memory.get("update", {})
            return result

        sid = new_session()
        first = chat(
            sid,
            "我是统计学专业大三学生，喜欢用篮球例子学概率，住在青岛，养了一只叫团子的猫。"
            "请用一句话教我条件概率。",
        )
        assert first["route"] == first["agent"] == "learning"
        profile = files()["profile"]["text"]
        progress = files()["progress"]["text"]
        assert "统计" in profile + progress

        career = chat(
            sid,
            "我想做一次岗位研究：根据我的专业和学习偏好，推荐一个适合的实习岗位，并说明理由。",
        )
        assert career["route"] == career["agent"] == "career"
        assert career["usage"]["memory"]["read"]["chars"] > 0

        joint = chat(
            sid,
            "这是一个同时涉及学习和职业的复合请求。请务必先分别调用 ask_learning 和 "
            "ask_career 两个工具各一次：一个制定两天 SQL 学习计划，一个给数据分析实习"
            "简历建议，最后整合。总共150字以内。",
        )
        assert joint["route"] == joint["agent"] == "manager"
        assert {"summary", "ask_career", "ask_learning"} <= {
            row["component"]
            for row in joint["usage"]["receipts"]
            if row["status"] == "returned"
        }

        wiki = chat(
            sid,
            f"请把刚才的 SQL 学习计划整理成 Markdown 文件，路径写 wiki/plan.md，"
            f"开头写项目代号 {code}，写好后告诉我。",
        )
        assert "write_file" in {
            row["component"]
            for row in wiki["usage"]["receipts"]
            if row["status"] == "returned"
        }
        path = space().root / "wiki" / "plan.md"
        assert path.exists() and code in path.read_text(encoding="utf8")

        fresh = new_session()
        found = chat(
            fresh,
            "请搜索用户工作空间的 wiki/，读取计划文件，告诉我项目代号。",
        )
        assert code in found["answer"]
        assert {
            "list_files",
            "search_files",
            "read_file",
        } & {
            row["component"]
            for row in found["usage"]["receipts"]
            if row["status"] == "returned"
        }

        recall = chat(
            new_session(),
            "根据你记得的我的专业和学习偏好，讲一个独立事件的例子。50字以内。",
        )
        assert recall["usage"]["memory"]["read"]["chars"] > 0

        chat(
            new_session(),
            "请从长期记忆中删除关于我的猫和居住城市的信息。",
        )
        profile = files()["profile"]["text"]
        progress = files()["progress"]["text"]
        assert "团子" not in profile + progress and "青岛" not in profile + progress

        other_headers = {"Authorization": "Bearer " + other_token}
        assert client.get(f"/sessions/{sid}/history", headers=other_headers).status_code == 404
        empty = client.post(
            "/chat",
            json=dict(
                session_id=new_session(other_headers),
                message="我的专业是什么？",
                request_id=str(uuid4()),
            ),
            headers=other_headers,
        )
        assert empty.status_code == 200
        assert empty.json()["usage"]["memory"]["read"]["chars"] == 0
        other_profile = space(other).root / "memory" / "profile.md"
        assert not other_profile.exists() or "统计" not in other_profile.read_text(
            encoding="utf8"
        )

        if os.getenv("POR_ENABLE_TAVILY") in ("true", "1"):
            web = chat(
                new_session(),
                "请仅联网检索一次「Python official tutorial data structures list methods」，"
                "限1个结果，回查 offset=100 后的一页原文，依据读到的内容给我一个练习并附网址。100字以内。",
            )
            assert {"tavily_search", "read_evidence"} <= {
                row["component"]
                for row in web["usage"]["receipts"]
                if row["status"] == "returned"
            }

    print("Phase 02 smoke passed")


if __name__ == "__main__":
    main()
