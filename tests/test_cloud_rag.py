"""Self-contained cloud adapter checks. No cloud access or credentials required."""

import json
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import Mock

import httpx
import numpy as np
import pytest

from por.config import Settings
from por.rag import chunking, parsing
from por.rag.bailian import BailianEmbedder, CloudError
from por.rag.milvus import KnowledgeIndex, MilvusIndexError

DATA = Path(__file__).parents[1] / "experiments/evaluation/datasets/rag_v2/documents"


@pytest.fixture
def cloud(monkeypatch):
    monkeypatch.setenv("POR_RAG_MODE", "cloud")
    monkeypatch.setenv("DASHSCOPE_API_KEY", "fixture-secret")
    monkeypatch.setenv("POR_RAG_MILVUS_TOKEN", "fixture-secret")
    monkeypatch.setenv("POR_RAG_MILVUS_URI", "https://fixture.invalid")
    monkeypatch.setenv("POR_RAG_WORKSPACE_ID", "")
    return Settings.from_env()


def test_modes(cloud, monkeypatch):
    assert cloud.rag_embedding_model == "text-embedding-v4"
    assert cloud.rag_dimension == 1024
    assert "fixture-secret" not in repr(cloud)
    assert "fixture-secret" not in cloud.model_dump_json()
    monkeypatch.setenv("POR_RAG_COLLECTION", "grow_knowledge_v1")
    with pytest.raises(ValueError):
        Settings.from_env()
    monkeypatch.setenv("POR_RAG_MODE", "local")
    assert Settings.from_env().rag_embedding_model == "BAAI/bge-m3"
    monkeypatch.setenv("POR_RAG_COLLECTION", cloud.rag_collection)
    with pytest.raises(ValueError):
        Settings.from_env()


def test_order_retry_and_normalize(cloud, monkeypatch):
    calls = []

    def reply(r):
        calls.append(json.loads(r.content))
        if len(calls) == 1:
            return httpx.Response(429, headers={"Retry-After": "1"})
        return httpx.Response(
            200,
            json={
                "usage": {"total_tokens": 5},
                "output": {
                    "embeddings": [
                        {"text_index": 1, "embedding": [0, 3] + [0] * 1022},
                        {"text_index": 0, "embedding": [2] + [0] * 1023},
                    ]
                },
            },
        )

    monkeypatch.setattr(time, "sleep", lambda n: None)
    e = BailianEmbedder(cloud)
    e.client = httpx.Client(transport=httpx.MockTransport(reply))
    v = e.encode_documents(["first", "last"])
    assert np.array_equal(v[:, :2], np.eye(2)) and v.shape == (2, 1024)
    assert calls[1]["parameters"]["text_type"] == "document"
    assert e.total_tokens == 5


@pytest.mark.parametrize("error", ["nan", "shape", "index", "missing", "timeout"])
def test_invalid_batch(cloud, error):
    e = BailianEmbedder(cloud)

    def reply(r):
        assert json.loads(r.content)["parameters"]["text_type"] == "query"
        if error == "timeout":
            raise httpx.ReadTimeout("fixture-secret")
        item = {"text_index": 1 if error == "index" else 0, "embedding": [1] * 1024}
        if error == "shape":
            item["embedding"].pop()
        if error == "nan":
            item["embedding"][0] = "NaN"
        return httpx.Response(
            200,
            json={
                "usage": {"total_tokens": 1},
                "output": {"embeddings": [] if error == "missing" else [item]},
            },
        )

    e.client = httpx.Client(transport=httpx.MockTransport(reply))
    with pytest.raises(CloudError) as info:
        e.encode_query("fixture-secret")
    assert "fixture-secret" not in str(info.value)


def test_index_version_guard(cloud):
    idx = KnowledgeIndex(cloud)
    idx.client = Mock()
    idx.client.describe_collection.return_value = {"description": "legacy-bge"}
    with pytest.raises(MilvusIndexError):
        idx.ensure_collection()
    idx.client.insert.assert_not_called()


def test_formats_and_bounds(cloud, tmp_path):
    pytest.importorskip("docling_core")
    for k in [
        "alice/网关限流配置说明.md",
        "alice/数据库优化记录.pdf",
        "alice/模拟笔试题.docx",
        "alice/系统设计课程讲义.pptx",
    ]:
        path = DATA / k
        parsed = parsing.parse_document(path, path.suffix[1:], cloud)
        chunks = chunking.chunk_document(dict(parsed, document_id="abc"), cloud)
        assert chunks
        assert [x["chunk_index"] for x in chunks] == list(range(len(chunks)))
        assert len({x["chunk_id"] for x in chunks}) == len(chunks)
        if path.suffix == ".md":
            assert (
                len(chunks) == 3
                and chunks[0]["locator"]["headings"][-1] == "令牌桶参数"
            )
        if path.suffix == ".pdf":
            assert chunks[1]["locator"]["page"] == 2
            with pytest.raises(parsing.ParseError):
                parsing.parse_document(
                    path, "pdf", cloud.model_copy(update={"rag_max_pages": 1})
                )
        if path.suffix == ".pptx":
            assert [x["locator"]["page"] for x in chunks] == [1, 2, 3, 4]
            assert chunks[2]["locator"]["section"] == "消息队列"
            assert "Kafka" in chunks[2]["text"]
            with pytest.raises(parsing.ParseError, match="页数"):
                parsing.parse_document(
                    path, "pptx", cloud.model_copy(update={"rag_max_pages": 3})
                )
    path = tmp_path / "big.txt"
    path.write_text("重复段落，长篇记录。" * 1000, encoding="utf8")
    d = parsing.parse_document(path, "txt", cloud)
    chunks = chunking.chunk_document(dict(d, document_id="x"), cloud)
    assert len(chunks) > 1 and all(len(x["text"].encode()) <= 8000 for x in chunks)
    with pytest.raises(parsing.ParseError, match="ParseX"):
        parsing.parse_document(DATA / "carol/手写面试笔记.png", "png", cloud)


def test_light_imports(cloud):
    if any(
        __import__("importlib.util").util.find_spec(x)
        for x in ("transformers", "torch")
    ):
        pytest.skip("Run with cloud group only")
    pytest.importorskip("docling_core")
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
from por.rag.chunking import chunk_document
from por.config import Settings
from por.rag.parsing import parse_document
from pathlib import Path
s=Settings.from_env()
d=parse_document(Path("experiments/evaluation/datasets/rag_v2/documents/alice/网关限流配置说明.md"),"md",s)
assert chunk_document(dict(d,document_id="fixture"),s)
assert not set(sys.modules).intersection({"torch","transformers","FlagEmbedding","docling"})
""",
        ],
        check=True,
    )


def test_parsex_pages(cloud, tmp_path, monkeypatch):
    import hashlib

    from por.rag import parsex

    s = cloud.model_copy(
        update={"rag_workspace_id": "test", "rag_signed_url_dir": str(tmp_path)}
    )
    path = DATA / "carol/手写面试笔记.png"
    link = tmp_path / (hashlib.sha256(path.read_bytes()).hexdigest() + ".url")
    link.write_text(
        "https://fixture.oss-cn-beijing.aliyuncs.com/x?Signature=private",
        encoding="utf8",
    )
    replies = iter(
        [
            {"biz_id": "1"},
            {"status": "processing"},
            {
                "status": "success",
                "page_count": 1,
                "successful_parsing_num": 2,
                "layouts": [{"text": "甲", "page_number": 1}],
            },
            {
                "status": "success",
                "page_count": 1,
                "successful_parsing_num": 2,
                "layouts": [{"text": "乙"}],
            },
        ]
    )
    monkeypatch.setattr(parsex, "post", lambda *a, **kw: {"data": next(replies)})
    monkeypatch.setattr(time, "sleep", lambda _: None)
    d = parsing.parse_document(path, "png", s)
    assert d["text"] == "甲\n\n乙"
    assert [r["locator"]["page"] for r in d["segments"]] == [1, None]


class _FakeResponse:
    def __init__(self, status=200, payload=None, headers=None):
        self.status_code = status
        self._payload = payload
        self.headers = headers or {}

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class _FakeParseClient:
    def __init__(self, *args, **kwargs):
        self.calls = []

    def post(self, url, **kwargs):
        self.calls.append(("POST", url, kwargs))
        if url.endswith("/files"):
            return _FakeResponse(
                200,
                {
                    "id": "file-data-abc",
                    "object": "file",
                    "purpose": "data",
                    "status": "processed",
                },
            )
        if url.endswith("/submit"):
            return _FakeResponse(200, {"data": {"biz_id": "parseX-abc"}})
        if url.endswith("/result"):
            return _FakeResponse(
                200,
                {
                    "data": {
                        "status": "success",
                        "page_count": 2,
                        "successful_parsing_num": 5,
                        "layouts": [
                            {
                                "type": "title",
                                "text": "标题\n",
                                "markdownContent": "# 标题",
                                "pageNum": 0,
                                "pos": [
                                    {"x": 10, "y": 20},
                                    {"x": 110, "y": 20},
                                    {"x": 110, "y": 40},
                                    {"x": 10, "y": 40},
                                ],
                            },
                            {
                                "type": "text",
                                "text": "正文",
                                "markdownContent": "**正文**",
                                "pageNum": 0,
                            },
                            {
                                "type": "table",
                                "text": "A B",
                                "markdownContent": "| A | B |\n| --- | --- |",
                                "pageNum": 1,
                            },
                            {
                                "type": "text",
                                "text": "   ",
                                "markdownContent": "",
                                "pageNum": 0,
                            },
                            {
                                "type": "text",
                                "text": "越界页",
                                "pageNum": 5,
                            },
                        ],
                    }
                },
            )
        return _FakeResponse(404)

    def delete(self, url, **kwargs):
        self.calls.append(("DELETE", url, kwargs))
        return _FakeResponse(200)

    def close(self):
        pass


def test_parsex_files_upload_field_mapping_and_cleanup(cloud, tmp_path, monkeypatch):
    from por.rag import parsex

    s = cloud.model_copy(
        update={"rag_workspace_id": "test", "rag_signed_url_dir": str(tmp_path / "links")}
    )
    path = DATA / "carol/手写面试笔记.png"
    fake = _FakeParseClient()
    monkeypatch.setattr(parsex.httpx, "Client", lambda *a, **k: fake)
    events = []
    parsed = parsing.parse_document(
        path,
        "png",
        s,
        on_upload=lambda file_id: events.append(("upload", file_id)),
        on_submit=lambda task: events.append(("submit", task)),
        on_cleanup=lambda file_id, error: events.append(("cleanup", file_id, error)),
    )
    assert parsed["method"] == "parsex"
    assert events == [
        ("upload", "file-data-abc"),
        ("submit", "parseX-abc"),
        ("cleanup", "file-data-abc", None),
    ]
    assert parsed["text"] == "标题\n\n正文\n\n| A | B |\n| --- | --- |\n\n越界页"
    assert "# 标题" not in parsed["text"] and "**正文**" not in parsed["text"]
    assert "A B" not in parsed["text"]
    segments = parsed["segments"]
    assert [x["locator"]["page"] for x in segments] == [1, 1, 2, None]
    assert [x["locator"]["page_index"] for x in segments] == [0, 0, 1, 5]
    assert segments[0]["locator"]["heading_path"] == ["标题"]
    assert segments[1]["locator"]["heading_path"] == ["标题"]
    assert segments[0]["locator"]["region"] == [10.0, 20.0, 110.0, 40.0]
    assert segments[0]["locator"]["coordinate_system"] == "parsex_layout_pos"
    assert segments[2]["item_type"] == "TableItem"
    # Verify Files API upload and OSS URL validation path.
    upload = next(call for call in fake.calls if call[1].endswith("/files"))
    assert upload[2]["headers"]["X-DashScope-Inner-Include-Url"] == "true"
    assert upload[2]["data"] == {"purpose": "data"}
    submit = next(call for call in fake.calls if call[1].endswith("/submit"))
    assert submit[2]["json"]["file_url"] == "oss://bailian/file-data-abc"
    assert submit[2]["headers"]["X-DashScope-OssResourceResolve"] == "enable"
    assert any(
        method == "DELETE" and url.endswith("/files/file-data-abc")
        for method, url, _ in fake.calls
    )


def test_parsex_submit_failure_cleans_upload_and_hides_details(cloud, tmp_path, monkeypatch):
    from por.rag import parsex

    s = cloud.model_copy(
        update={"rag_workspace_id": "test", "rag_signed_url_dir": str(tmp_path)}
    )
    path = DATA / "carol/手写面试笔记.png"
    calls = []

    class Client(_FakeParseClient):
        def post(self, url, **kwargs):
            calls.append(("POST", url, kwargs))
            if url.endswith("/files"):
                return _FakeResponse(200, {"id": "file-data-abc"})
            if url.endswith("/submit"):
                return _FakeResponse(
                    400,
                    {
                        "code": "FileUrlLegal",
                        "message": "https://secret.example/signature?Signature=leak",
                    },
                )
            return _FakeResponse(404)

        def delete(self, url, **kwargs):
            calls.append(("DELETE", url, kwargs))
            return _FakeResponse(200)

    monkeypatch.setattr(parsex.httpx, "Client", lambda *a, **k: Client())
    events = []
    with pytest.raises(CloudError) as info:
        parsing.parse_document(
            path,
            "png",
            s,
            on_upload=lambda file_id: events.append(("upload", file_id)),
            on_cleanup=lambda file_id, error: events.append(("cleanup", file_id, error)),
        )
    message = str(info.value)
    assert "HTTP 400" in message and "FileUrlLegal" in message
    assert "secret.example" not in message and "Signature" not in message
    assert sum(1 for method, url, _ in calls if method == "POST" and url.endswith("/submit")) == 1
    assert any(method == "DELETE" and url.endswith("/files/file-data-abc") for method, url, _ in calls)
    assert events == [("upload", "file-data-abc"), ("cleanup", "file-data-abc", None)]


def test_parsex_cleanup_failure_is_reported_and_resume_skips_submit(cloud, tmp_path, monkeypatch):
    from por.rag import parsex

    s = cloud.model_copy(
        update={"rag_workspace_id": "test", "rag_signed_url_dir": str(tmp_path)}
    )
    path = DATA / "carol/手写面试笔记.png"
    calls = []

    class Client(_FakeParseClient):
        def post(self, url, **kwargs):
            calls.append(("POST", url, kwargs))
            if url.endswith("/files"):
                return _FakeResponse(200, {"id": "file-data-abc"})
            if url.endswith("/submit"):
                return _FakeResponse(200, {"data": {"biz_id": "parseX-abc"}})
            if url.endswith("/result"):
                return _FakeResponse(
                    200,
                    {
                        "data": {
                            "status": "success",
                            "page_count": 1,
                            "successful_parsing_num": 1,
                            "layouts": [{"type": "text", "text": "正文", "pageNum": 0}],
                        }
                    },
                )
            return _FakeResponse(404)

        def delete(self, url, **kwargs):
            calls.append(("DELETE", url, kwargs))
            return _FakeResponse(503, {"code": "Busy"})

        def close(self):
            pass

    monkeypatch.setattr(parsex.httpx, "Client", lambda *a, **k: Client())
    monkeypatch.setattr(parsex.time, "sleep", lambda _: None)
    cleanups = []
    parsed = parsing.parse_document(
        path, "png", s, on_cleanup=lambda file_id, error: cleanups.append((file_id, error))
    )
    assert parsed["text"] == "正文"
    assert cleanups and cleanups[0][0] == "file-data-abc" and cleanups[0][1]
    assert sum(1 for method, *_ in calls if method == "DELETE") == 3
    # Resuming a saved remote task must not upload or submit again.
    calls.clear()
    parsed2 = parsing.parse_document(
        path,
        "png",
        s,
        parse_id="parseX-abc",
        file_id="file-data-abc",
        on_cleanup=lambda file_id, error: cleanups.append((file_id, error)),
    )
    assert parsed2["text"] == "正文"
    assert not [call for call in calls if call[1].endswith("/files") or call[1].endswith("/submit")]
    assert any(method == "DELETE" and url.endswith("/files/file-data-abc") for method, url, _ in calls)


def test_parsex_poll_timeout_cleans_up(cloud, tmp_path, monkeypatch):
    from por.rag import parsex

    s = cloud.model_copy(
        update={"rag_workspace_id": "test", "rag_signed_url_dir": str(tmp_path)}
    )
    path = DATA / "carol/手写面试笔记.png"
    calls = []
    ticks = iter([0, 20, 40, 60, 80, 100, 120, 140])

    class Client(_FakeParseClient):
        def post(self, url, **kwargs):
            calls.append(("POST", url, kwargs))
            if url.endswith("/files"):
                return _FakeResponse(200, {"id": "file-data-abc"})
            if url.endswith("/submit"):
                return _FakeResponse(200, {"data": {"biz_id": "parseX-abc"}})
            return _FakeResponse(200, {"data": {"status": "processing"}})

        def delete(self, url, **kwargs):
            calls.append(("DELETE", url, kwargs))
            return _FakeResponse(200)

        def close(self):
            pass

    monkeypatch.setattr(parsex.httpx, "Client", lambda *a, **k: Client())
    monkeypatch.setattr(parsex.time, "monotonic", lambda: next(ticks, 1000))
    monkeypatch.setattr(parsex.time, "sleep", lambda _: None)
    with pytest.raises(Exception) as info:
        parsing.parse_document(path, "png", s)
    assert type(info.value).__name__ == "RemoteTimeoutError"
    assert any(method == "DELETE" and url.endswith("/files/file-data-abc") for method, url, _ in calls)
    assert "secret" not in str(info.value)
