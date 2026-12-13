import base64
import json
from io import BytesIO
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from pydantic import ValidationError

from por.api import app
from por.brief import Approval, Clarification, PlanDecision, ResearchRequest
from por.cli import main
from por.data_platform.evidence import load_case
from por.images import ImageInput, InvalidImage, validate_images
from por.report import InvalidReport, cite_report


def test_report_uses_top_level_citations_and_one_index():
    evidence = list(load_case("xibei-2025-09").evidence)
    report = cite_report(
        "# 报告\n[WEB-01、WEB-04] [KB-01]\n### 证据索引\n[WEB-05]", evidence
    )
    assert report.citations == ["WEB-01", "WEB-04", "KB-01"]
    assert report.markdown.count("证据索引") == 1
    assert "[WEB-01]、[WEB-04]" in report.markdown
    assert "https://finance.sina.com.cn/" in report.markdown
    assert "合成企业内部资料" in report.markdown


@pytest.mark.parametrize(
    "text", ["[WEB-99] [KB-01]", "正文\n## 证据索引\n[WEB-01] [KB-01]"]
)
def test_report_rejects_unknown_or_index_only_evidence(text):
    with pytest.raises(InvalidReport):
        cite_report(text, list(load_case("xibei-2025-09").evidence))


def test_brief_contract_rejects_mixed_decisions():
    with pytest.raises(ValidationError):
        PlanDecision(
            action="ready", questions=[{"id": "scope", "text": "范围"}], brief_md="任务"
        )
    with pytest.raises(ValidationError):
        Approval(version=1, decision="approve", brief_md="越过重新审批")
    with pytest.raises(ValidationError):
        Clarification(version=1, skip=True, answers={"scope": "核对回应"})
    with pytest.raises(ValidationError):
        Approval(version=1, decision="revise", brief_md="人工编辑", feedback="AI 修改")
    assert (
        Approval(version=1, decision="revise", feedback="修正范围").feedback
        == "修正范围"
    )


def test_image_metadata_and_validation(monkeypatch):
    stream = BytesIO()
    Image.new("RGB", (8, 8), "white").save(stream, "PNG")
    content = stream.getvalue()
    blob = ImageInput(
        name="../capture.png",
        media_type="image/png",
        data=base64.b64encode(content).decode(),
    )
    (upload,) = validate_images([blob])
    assert upload.content == content and upload.metadata["name"] == "capture.png"
    assert len(upload.metadata["sha256"]) == 64 and "data" not in upload.metadata
    with pytest.raises(InvalidImage):
        validate_images([blob.model_copy(update={"media_type": "image/jpeg"})])
    with pytest.raises(InvalidImage):
        validate_images([blob.model_copy(update={"data": "!bad!"})])
    with pytest.raises(ValidationError):
        ResearchRequest(images=[blob] * 5)
    monkeypatch.setattr("por.images.MAX_IMAGES_BYTES", len(content))
    with pytest.raises(InvalidImage, match="byte limit"):
        validate_images([blob, blob])


def test_api_requires_bearer_and_idempotency_key_before_submission(monkeypatch):
    monkeypatch.setenv("POR_API_TOKENS", '{"reviewer":"local-review-token-123"}')
    with TestClient(app) as client:
        assert client.post("/runs", json={}).status_code == 401
        auth = {"Authorization": "Bearer local-review-token-123"}
        assert client.post("/runs", headers=auth, json={}).status_code == 422
        assert (
            client.post(
                "/runs",
                headers={**auth, "Idempotency-Key": "seed"},
                json={"case_id": "unknown"},
            ).status_code
            == 422
        )


def test_cli_submits_same_http_contract(monkeypatch, capsys):
    monkeypatch.setenv("POR_API_TOKEN", "local-review-token-123")
    monkeypatch.setenv("POR_API_URL", "http://por.test")
    expected_id = str(uuid4())
    original_client = httpx.Client

    def handle(request):
        assert request.method == "POST" and request.url.path == "/runs"
        assert request.headers["Idempotency-Key"] == "replay-1"
        assert request.headers["Authorization"] == "Bearer local-review-token-123"
        assert json.loads(request.content) == {
            "case_id": "xibei-2025-09",
            "focus": "知情权",
        }
        return httpx.Response(202, json={"id": expected_id, "status": "queued"})

    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kwargs: original_client(
            transport=httpx.MockTransport(handle), **kwargs
        ),
    )
    assert main(["run", "--key", "replay-1", "--focus", "知情权"]) == 0
    assert json.loads(capsys.readouterr().out)["id"] == expected_id
