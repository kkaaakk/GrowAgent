"""Optional ParseX adapter. Never expose the workspace or publish uploaded files."""

import hashlib
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx

from por.rag.bailian import CloudError, post
from por.rag.parsing import ParseError


def _source(path, s):
    if not s.rag_workspace_id or not s.rag_signed_url_dir:
        raise ParseError("复杂文档需要百炼 ParseX 和经授权的私有文件通道，原件已保留")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    # Only a trusted operator can provision this read-only mapping. Never use source_url.
    link = Path(s.rag_signed_url_dir) / (digest + ".url")
    if not link.is_file() or link.stat().st_size > 8192:
        raise ParseError("未提供该文档的临时授权，请联系管理员")
    url = link.read_text(encoding="utf-8-sig").strip()
    parts = urlsplit(url)
    args = parse_qs(parts.query)
    if (
        parts.scheme != "https"
        or not (parts.hostname or "").endswith(".aliyuncs.com")
        or parts.username
        or parts.fragment
        or not ("Signature" in args or "x-oss-signature" in args)
    ):
        raise ParseError("需要私有 OSS 临时签名地址")
    return url


def layouts(path, typ, s, *, parse_id=None, on_submit=None):
    url = None if parse_id else _source(path, s)
    base = f"https://{s.rag_workspace_id}.cn-beijing.maas.aliyuncs.com/api/v2/apps/parse-x/parse/"
    deadline = time.monotonic() + s.rag_task_timeout
    with httpx.Client(timeout=s.rag_timeout) as client:
        task = (
            parse_id
            or post(
                client,
                base + "submit",
                {
                    "file_url": url,
                    "file_name": "document." + typ,
                    "processing": {"doc_processing_config": {"layout_position": True}},
                    "output": {
                        "layout_table_format": "markdown",
                        "output_file_format": ["markdown"],
                    },
                },
                s.rag_retries,
                submit=True,
            )["data"]["biz_id"]
        )
        if on_submit and not parse_id:
            on_submit(task)
        start = 0
        while time.monotonic() < deadline:
            data = post(
                client,
                base + "result",
                {"biz_id": task, "step_start": start, "step_size": 100},
                s.rag_retries,
            )["data"]
            if data["status"] in ("init", "processing"):
                time.sleep(2)
                continue
            if data["status"] != "success":
                raise CloudError("百炼文档解析失败")
            if int(data.get("page_count") or 0) > s.rag_max_pages:
                raise ParseError("解析页数超限")
            total = int(data["successful_parsing_num"])
            batch = data.get("layouts")
            if not batch or start + len(batch) > total:
                raise CloudError("百炼解析结果缺少布局或分片")
            for item in batch:
                value = item.get("text") or item.get("content")
                if not isinstance(value, str):
                    raise CloudError("无法确认百炼布局字段，拒绝部分入库")
                # Only trust explicit one-based page numbers. Preserve raw geometry
                # separately until a coordinate transform has been calibrated.
                page = item.get("page_number")
                if type(page) is not int or not 1 <= page <= int(
                    data.get("page_count") or 0
                ):
                    page = None
                yield (
                    value,
                    dict(
                        page=page,
                        layout_type=item.get("type"),
                        raw_position=item.get("position"),
                        source_offset=None,
                    ),
                )
            start += len(batch)
            if start == total:
                return
        raise CloudError("百炼解析超时，请检查远程任务状态")
