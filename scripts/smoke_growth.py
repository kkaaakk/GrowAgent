"""Paid synthetic smoke on a dedicated development database and real providers."""

import json
import os
from uuid import uuid4

from fastapi.testclient import TestClient

from por.api import app


def main():
    owner = "smoke_" + uuid4().hex
    token, second = uuid4().hex, uuid4().hex
    os.environ.update(
        POR_API_TOKENS=json.dumps({owner: token, owner + "_other": second}),
        POR_RECENT_TURNS="1",
        POR_SUMMARY_THRESHOLD_CHARS="1",
        POR_ENABLE_MEMORY="true",
        POR_EVIDENCE_PREVIEW_CHARS="100",
    )
    other = {"Authorization": "Bearer " + second}

    with TestClient(app, headers={"Authorization": "Bearer " + token}) as client:

        def new_session():
            res = client.post("/sessions")
            res.raise_for_status()
            return res.json()["session_id"]

        def chat(sid, message, stream=False):
            res = client.post(
                "/chat",
                json=dict(
                    session_id=sid,
                    message=message,
                    request_id=str(uuid4()),
                    stream=stream,
                ),
            )
            res.raise_for_status()
            if stream:
                preview = ""
                for pair in res.text.strip().split("\n\n"):
                    event, line = pair.splitlines()
                    result = json.loads(line[6:])
                    if event == "event: reset":
                        preview = ""
                    elif event == "event: delta":
                        preview += result["text"]
                assert event == "event: done", result
                assert preview == result["answer"]
            else:
                result = res.json()
            u = result["usage"]
            print(json.dumps(result, ensure_ascii=False), flush=True)
            assert result["status"] == "completed" and not u["unknown_model_usage"]
            assert (
                client.get("/runs/" + result["run_id"], headers=other).status_code
                == 404
            )
            return result

        sid = new_session()
        first = chat(
            sid,
            "我是统计学专业大三学生，喜欢用篮球例子学概率，请用一句话教我条件概率。",
        )
        assert first["route"] == first["agent"] == "learning"
        second_run = chat(
            sid, "结合我的专业，推荐一个适合我的实习岗位，简短说明理由。", True
        )
        assert second_run["route"] == second_run["agent"] == "career"
        joint = chat(
            sid,
            "请分别制定一个两天的 SQL 学习计划，并给一条数据分析实习岗位的简历建议，最后整合。总共150字以内。",
            True,
        )
        assert joint["route"] == joint["agent"] == "manager"
        assert {"summary", "ask_career", "ask_learning"} <= {
            r["component"]
            for r in joint["usage"]["receipts"]
            if r["status"] == "returned"
        }
        assert len(client.get(f"/sessions/{sid}/history").json()) == 6
        assert client.get(f"/sessions/{sid}/history", headers=other).status_code == 404
        recalled = chat(
            new_session(), "根据我的专业和学习偏好，讲一个独立事件的例子。50字以内。"
        )
        assert recalled["usage"]["memory"]["recall"]["count"] > 0
        assert not client.get("/memories", headers=other).json()
        item = client.get("/memories").json()[0]
        path = "/memories/" + item["id"]
        edit = {"text": "偏好用体育案例学习统计学"}
        assert client.patch(path, json=edit, headers=other).status_code == 404
        assert client.delete(path, headers=other).status_code == 404
        assert client.patch(path, json=edit).status_code == 204
        assert any(
            i["id"] == item["id"] and i["memory"] == edit["text"]
            for i in client.get("/memories").json()
        )
        assert client.delete(path).status_code == 204
        assert not any(i["id"] == item["id"] for i in client.get("/memories").json())
        print("Mem0 CRUD and isolation passed")
        if os.getenv("POR_ENABLE_TAVILY") in ("true", "1"):
            web = chat(
                new_session(),
                "请仅联网检索一次「Python official tutorial data structures list methods」，限1个结果，回查 offset=100 后的一页原文，依据读到的内容给我一个练习并附网址。100字以内。",
                True,
            )
            assert {"tavily_search", "read_evidence"} <= {
                r["component"]
                for r in web["usage"]["receipts"]
                if r["status"] == "returned"
            }


if __name__ == "__main__":
    main()
