"""Optional ParseX adapter. Never expose credentials, signed URLs or document text."""

from __future__ import annotations

import logging
import math
import os
import re
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx

from por.rag.bailian import (
    CloudError,
    RemoteTimeoutError,
    TransientCloudError,
    post,
)
from por.rag.parsing import ParseError, sha256_file

log = logging.getLogger(__name__)

FILES_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1/files"
_FILE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_BIZ_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,256}$")
_SAFE_CODE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


def _response_code(response) -> str:
    """Return only a short machine code from an error response, never text/URLs."""
    try:
        body = response.json()
    except Exception:
        return ""
    if not isinstance(body, dict):
        return ""
    code = body.get("code")
    if not code and isinstance(body.get("error"), dict):
        code = body["error"].get("code")
    value = str(code or "")
    return f"（{value}）" if _SAFE_CODE.fullmatch(value) else ""


def _safe_status_error(action: str, response) -> str:
    return f"百炼{action}失败 HTTP {response.status_code}{_response_code(response)}"


def _presigned_source(path: Path, s) -> str | None:
    """Read a trusted operator-provisioned short-lived HTTPS OSS mapping, if any."""
    if not s.rag_signed_url_dir:
        return None
    digest = sha256_file(path)
    # Only a trusted operator can provision this read-only mapping. Never use source_url.
    link = Path(s.rag_signed_url_dir) / (digest + ".url")
    if not link.exists():
        return None
    if not link.is_file() or link.stat().st_size > 8192:
        raise ParseError("临时授权映射无效，请联系管理员")
    url = link.read_text(encoding="utf-8-sig").strip()
    parts = urlsplit(url)
    args = parse_qs(parts.query)
    if (
        parts.scheme != "https"
        or not (parts.hostname or "").endswith(".aliyuncs.com")
        or parts.username
        or parts.fragment
        or not parts.path
        or not ("Signature" in args or "x-oss-signature" in args)
    ):
        raise ParseError("需要私有 OSS 临时签名地址")
    return url


def _source(path: Path, s):
    """Return (url, uploaded_file_id, needs_cleanup) for a validated private source."""
    if not s.rag_workspace_id:
        raise ParseError("复杂文档需要百炼 ParseX 和经授权的私有文件通道，原件已保留")
    presigned = _presigned_source(path, s)
    if presigned:
        # The presigned URL is an operator-provisioned capability; do not copy or upload.
        return presigned, None, False
    return None, None, True


def _upload_file(client, path: Path, typ: str, s) -> str:
    """Upload a private synthetic/user file via DashScope Files API. Returns file id."""
    key = os.getenv("DASHSCOPE_API_KEY")
    if not key:
        raise CloudError("百炼凭据未配置")
    content = path.read_bytes()
    name = "document." + typ
    headers = {
        "Authorization": f"Bearer {key}",
        "X-DashScope-Inner-Include-Url": "true",
    }
    last_error = True
    for attempt in range(s.rag_retries + 1):
        delay = 2**attempt
        try:
            response = client.post(
                FILES_URL,
                headers=headers,
                data={"purpose": "data"},
                files={"file": (name, content, "application/octet-stream")},
            )
            if response.status_code == 200:
                body = response.json()
                file_id = body.get("id") if isinstance(body, dict) else None
                if not isinstance(file_id, str) or not _FILE_ID.fullmatch(file_id):
                    raise CloudError("百炼文件上传返回无效文件编号")
                return file_id
            retryable = response.status_code in (429, 500, 502, 503, 504)
            if not retryable:
                raise CloudError(_safe_status_error("文件上传", response))
            after = response.headers.get("Retry-After", "")
            if after.isdigit():
                delay = max(delay, min(20, int(after)))
            last_error = True
        except httpx.TransportError as exc:
            # Connect failures are safe to retry; an ambiguous read timeout may have
            # created a file already, so do not duplicate it blindly.
            if not isinstance(
                exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
            ):
                raise CloudError("百炼文件上传响应超时或中断，请核对后重试") from None
        except ValueError:
            raise CloudError("百炼文件上传响应格式错误") from None
        if attempt < s.rag_retries:
            time.sleep(delay)
    if last_error:
        raise TransientCloudError("百炼文件上传暂不可用或限流，请稍后重试")
    raise TransientCloudError("百炼文件上传暂不可用或限流，请稍后重试")


def delete_file(file_id: str, s, client=None) -> bool:
    """Delete an uploaded temporary file. Raises on exhausted retryable failure."""
    if not isinstance(file_id, str) or not _FILE_ID.fullmatch(file_id):
        raise ParseError("无效的临时文件编号")
    key = os.getenv("DASHSCOPE_API_KEY")
    if not key:
        raise CloudError("百炼凭据未配置")
    owned = client is None
    if owned:
        client = httpx.Client(timeout=s.rag_timeout)
    try:
        headers = {"Authorization": f"Bearer {key}"}
        for attempt in range(s.rag_retries + 1):
            delay = 2**attempt
            try:
                response = client.delete(
                    f"{FILES_URL}/{file_id}", headers=headers
                )
                if response.status_code in (200, 204, 404):
                    return True
                retryable = response.status_code in (429, 500, 502, 503, 504)
                if not retryable:
                    raise CloudError(_safe_status_error("文件清理", response))
                after = response.headers.get("Retry-After", "")
                if after.isdigit():
                    delay = max(delay, min(20, int(after)))
            except httpx.TransportError:
                pass
            if attempt < s.rag_retries:
                time.sleep(delay)
        raise TransientCloudError("百炼临时文件清理暂不可用")
    finally:
        if owned:
            client.close()


def _cleanup(file_id, s, client, on_cleanup):
    """Best-effort cleanup; failures are reported for durable compensation."""
    if not file_id:
        if on_cleanup:
            try:
                on_cleanup(None, None)
            except Exception:
                log.warning("ParseX cleanup callback failed")
        return
    error = None
    try:
        delete_file(file_id, s, client)
    except Exception as exc:  # noqa: BLE001 - cleanup must never mask parse result
        error = (
            str(exc)
            if isinstance(exc, CloudError)
            else "百炼临时文件清理失败"
        )
        log.warning("ParseX temporary file cleanup pending file_id=%s", file_id)
    if on_cleanup:
        try:
            on_cleanup(file_id, error)
        except Exception:
            log.warning("ParseX cleanup ledger callback failed file_id=%s", file_id)


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _position(pos):
    """Validate and map ParseX pos without inventing coordinates."""
    if not isinstance(pos, (list, tuple)) or len(pos) > 64 or not pos:
        return None, None
    xs, ys = [], []
    for item in pos:
        if isinstance(item, dict):
            x, y = item.get("x"), item.get("y")
        elif isinstance(item, (list, tuple)) and len(item) == 2:
            x, y = item
        else:
            return None, None
        if not (_number(x) and _number(y)):
            return None, None
        xs.append(float(x))
        ys.append(float(y))
    if not xs:
        return None, None
    # Preserve the raw points and a directly derived bounding box; never infer scale/origin.
    try:
        import json

        raw = json.loads(json.dumps(pos))
    except Exception:
        raw = None
    region = [
        round(min(xs), 2),
        round(min(ys), 2),
        round(max(xs), 2),
        round(max(ys), 2),
    ]
    return raw, region


def _page_of(item, page_count):
    """Map ParseX zero-based pageNum (or legacy one-based page_number) to 1-based page."""
    pn = item.get("pageNum")
    if pn is not None:
        if isinstance(pn, bool):
            return None, pn
        if isinstance(pn, int):
            value = pn
        elif isinstance(pn, str) and re.fullmatch(r"-?\d+", pn.strip()):
            value = int(pn.strip())
        else:
            return None, pn
        if page_count and 0 <= value < page_count:
            return value + 1, value
        return None, value
    legacy = item.get("page_number")
    if isinstance(legacy, int) and not isinstance(legacy, bool):
        if page_count and 1 <= legacy <= page_count:
            return legacy, legacy - 1
        return None, legacy
    return None, None


def _layout_text(item, layout_type):
    """Select one canonical text per layout; never enqueue text and markdown twice."""
    text_value = item.get("text")
    md_value = item.get("markdownContent")
    if text_value is not None and not isinstance(text_value, str):
        raise CloudError("无法确认百炼布局字段，拒绝部分入库")
    if md_value is not None and not isinstance(md_value, str):
        raise CloudError("无法确认百炼布局字段，拒绝部分入库")
    text = text_value.strip() if isinstance(text_value, str) else ""
    md = md_value.strip() if isinstance(md_value, str) else ""
    if layout_type == "table":
        # Tables need their structure; markdownContent is the same table, not extra text.
        value = md or text
    else:
        value = text or md
    return value


def _update_headings(headings, value, item):
    """Maintain the best available heading path from ParseX title/section markers."""
    raw = item.get("subType") or item.get("sub_type") or item.get("level")
    level = None
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1:
        level = raw
    elif isinstance(raw, str):
        match = re.fullmatch(r"(?:h|heading[-_ ]?|level[-_ ]?)?(\d+)", raw.strip(), re.I)
        if match:
            level = int(match.group(1))
    title = value.splitlines()[0].strip() if value else ""
    if not title:
        return headings
    if level is not None:
        return headings[: max(0, level - 1)] + [title]
    if not headings:
        return [title]
    if headings[0] == title:
        return [title]
    # ParseX usually exposes no title level. Keep the first title as document root
    # and replace the current section; never invent deeper levels.
    return [headings[0], title]


def _iter_layouts(
    path,
    typ,
    s,
    *,
    parse_id=None,
    file_id=None,
    on_submit=None,
    on_upload=None,
    on_cleanup=None,
    metrics=None,
):
    client = httpx.Client(timeout=s.rag_timeout)
    uploaded_id = None
    url = None
    task = parse_id
    headings: list[str] = []
    try:
        if not s.rag_workspace_id:
            raise ParseError("复杂文档需要百炼 ParseX 和经授权的私有文件通道，原件已保留")
        if parse_id:
            if not isinstance(parse_id, str) or not _BIZ_ID.fullmatch(parse_id):
                raise CloudError("远程解析任务编号无效")
            uploaded_id = file_id if file_id and _FILE_ID.fullmatch(file_id) else None
        else:
            presigned, _, _ = _source(path, s)
            if presigned:
                url = presigned
            else:
                uploaded_id = _upload_file(client, path, typ, s)
                url = "oss://bailian/" + uploaded_id
                if on_upload:
                    on_upload(uploaded_id)
        base = (
            f"https://{s.rag_workspace_id}.cn-beijing.maas.aliyuncs.com"
            "/api/v2/apps/parse-x/parse/"
        )
        deadline = time.monotonic() + s.rag_task_timeout
        if not task:
            result = post(
                client,
                base + "submit",
                {
                    "file_url": url,
                    "file_name": "document." + typ,
                    "processing": {
                        "doc_processing_config": {"layout_position": True}
                    },
                    "output": {
                        "layout_table_format": "markdown",
                        "output_file_format": ["markdown"],
                    },
                },
                s.rag_retries,
                submit=True,
                headers={"X-DashScope-OssResourceResolve": "enable"},
            )
            data = result.get("data") if isinstance(result, dict) else None
            task = data.get("biz_id") if isinstance(data, dict) else None
            if not isinstance(task, str) or not _BIZ_ID.fullmatch(task):
                raise CloudError("百炼文档解析提交未返回任务编号")
        if on_submit and not parse_id:
            on_submit(task)

        start = 0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RemoteTimeoutError("百炼解析超时，请检查远程任务状态")
            cycle_started = time.perf_counter()
            payload = post(
                client,
                base + "result",
                {"biz_id": task, "step_start": start, "step_size": 100},
                s.rag_retries,
            )
            data = payload.get("data") if isinstance(payload, dict) else None
            if not isinstance(data, dict):
                raise CloudError("百炼解析结果格式异常")
            status = data.get("status")
            if status in ("init", "processing", "queued", "running"):
                wait = min(2.0, max(0.0, deadline - time.monotonic()))
                if wait > 0:
                    time.sleep(wait)
                if metrics is not None:
                    metrics["parsex_polls"] = metrics.get("parsex_polls", 0) + 1
                    metrics["parsex_poll_ms"] = round(
                        metrics.get("parsex_poll_ms", 0.0)
                        + (time.perf_counter() - cycle_started) * 1000,
                        3,
                    )
                continue
            if metrics is not None:
                metrics["parsex_polls"] = metrics.get("parsex_polls", 0) + 1
                metrics["parsex_poll_ms"] = round(
                    metrics.get("parsex_poll_ms", 0.0)
                    + (time.perf_counter() - cycle_started) * 1000,
                    3,
                )
            if status != "success":
                if status in ("failed", "fail", "error"):
                    raise CloudError("百炼文档解析失败")
                raise CloudError("百炼文档解析返回未知状态")
            try:
                page_count = int(data.get("page_count") or 0)
                total = int(data.get("successful_parsing_num") or 0)
            except (TypeError, ValueError):
                raise CloudError("百炼解析计数异常") from None
            if page_count < 0 or total < 0:
                raise CloudError("百炼解析计数异常")
            if page_count > s.rag_max_pages:
                raise ParseError("解析页数超限")
            batch = data.get("layouts")
            if batch is None:
                batch = []
            if not isinstance(batch, list):
                raise CloudError("百炼解析结果布局格式异常")
            if total == 0:
                if batch:
                    total = len(batch)
                elif start == 0:
                    return
            if start + len(batch) > total or (start < total and not batch):
                raise CloudError("百炼解析结果缺少布局或分片")
            for item in batch:
                if not isinstance(item, dict):
                    raise CloudError("百炼解析结果布局格式异常")
                layout_type = str(item.get("type") or "").strip().lower()
                value = _layout_text(item, layout_type)
                if not value.strip():
                    continue
                if layout_type in ("title", "heading", "section_header"):
                    headings = _update_headings(headings, value, item)
                page, page_index = _page_of(item, page_count)
                raw_pos, region = _position(item.get("pos"))
                loc = dict(
                    page=page,
                    page_index=page_index,
                    layout_type=layout_type,
                    raw_position=raw_pos,
                    source_offset=None,
                    heading_path=list(headings),
                )
                if region is not None:
                    loc["region"] = region
                    loc["coordinate_system"] = "parsex_layout_pos"
                if layout_type == "table":
                    loc["item_type"] = "TableItem"
                yield value, loc
            start += len(batch)
            if start >= total:
                return
    finally:
        _cleanup(uploaded_id, s, client, on_cleanup)
        client.close()


def layouts(
    path,
    typ,
    s,
    *,
    parse_id=None,
    file_id=None,
    on_submit=None,
    on_upload=None,
    on_cleanup=None,
    metrics=None,
):
    """Yield `(text, locator)` layouts in API reading order.

    The uploaded Files API object is always cleaned up on success, failure and
    timeout; cleanup failures are reported through `on_cleanup` for retry.
    """
    yield from _iter_layouts(
        path,
        typ,
        s,
        parse_id=parse_id,
        file_id=file_id,
        on_submit=on_submit,
        on_upload=on_upload,
        on_cleanup=on_cleanup,
        metrics=metrics,
    )
