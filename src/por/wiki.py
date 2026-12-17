"""Personal growth Wiki: page metadata, index maintenance and user management.

Markdown pages are the authoritative data; ``wiki/index.md`` is a derived file
that can always be regenerated. The program owns timestamps, source records and
the index, while business agents own the page body.
"""

from __future__ import annotations

import logging
import os
import re
from datetime import date, datetime
from pathlib import Path, PurePosixPath

import yaml

from por.harness import RunMemory
from por.workspace import NotFound, UserWorkspace

log = logging.getLogger(__name__)
FRONT_MATTER = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n?", re.DOTALL)
INDEX = "index.md"
MAX_PAGES = 500
MAX_TAGS = 12
MAX_SOURCES = 50
METRIC = re.compile(
    r"\d+(?:\.\d+)?\s*(?:%|％|个百分点|pct|ms|毫秒|秒|分钟|小时|倍|qps|万|亿|p99)",
    re.IGNORECASE,
)


class WikiMetadataError(ValueError):
    pass


class WikiPathError(ValueError):
    pass


def member_path(path: str, *, require_wiki: bool = True) -> str:
    """Normalize an agent/tool path into a path relative to the wiki root."""
    if not isinstance(path, str):
        raise WikiPathError("The Wiki path must be a string.")
    value = path.strip()
    if value.startswith("/") or "\\" in value or "\x00" in value:
        raise WikiPathError("Use a relative Wiki path with forward slashes.")
    if require_wiki:
        if value == "wiki" or value.startswith("wiki/"):
            value = value[5:].lstrip("/") if value.startswith("wiki/") else ""
        else:
            raise WikiPathError("Wiki pages must live under wiki/.")
    parts = PurePosixPath(value).parts
    if (
        not parts
        or len(parts) > 8
        or any(part in ("", ".", "..") for part in parts)
        or not value.endswith(".md")
    ):
        raise WikiPathError("Use a .md path inside the wiki directory.")
    relative = "/".join(parts)
    if relative == INDEX:
        raise WikiPathError("wiki/index.md is maintained by the program.")
    return relative


def workspace_path(relative: str) -> str:
    return f"wiki/{relative}"


def _split(content: str) -> tuple[dict | None, str]:
    match = FRONT_MATTER.match(content)
    if not match:
        return None, content
    try:
        data = yaml.safe_load(match.group(1))
    except yaml.YAMLError as exc:
        raise WikiMetadataError("Wiki Front Matter is not valid YAML.") from exc
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise WikiMetadataError("Wiki Front Matter must be a YAML mapping.")
    return data, content[match.end() :]


def _derive_title(body: str, fallback: str) -> str:
    for line in body.splitlines():
        value = line.strip()
        if value.startswith("#"):
            title = value.lstrip("#").strip()
            if title:
                return title[:200]
        elif value:
            return value[:80]
    return (fallback or "未命名页面")[:200]


def _derive_summary(body: str) -> str:
    lines = []
    for line in body.splitlines():
        value = line.strip()
        if not value or value.startswith("#"):
            continue
        lines.append(value)
        if sum(len(item) for item in lines) >= 160:
            break
    return " ".join(lines)[:200]


def _tags(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        value = [part.strip() for part in re.split(r"[,，、]", value)]
    if not isinstance(value, (list, tuple)):
        return []
    tags = []
    for item in value:
        if not isinstance(item, str):
            continue
        tag = item.strip()
        if tag and len(tag) <= 40 and tag not in tags:
            tags.append(tag)
        if len(tags) >= MAX_TAGS:
            break
    return tags


def _source(value) -> dict | None:
    if not isinstance(value, dict):
        return None
    allowed = ("session_id", "run_id", "document_id", "chunk_id")
    item = {}
    for key in allowed:
        raw = value.get(key)
        if isinstance(raw, str) and 0 < len(raw) <= 160:
            item[key] = raw
    if not item:
        return None
    locator = value.get("locator")
    if isinstance(locator, str) and len(locator) <= 500:
        item["locator"] = locator
    return item


def _sources(value, existing: list[dict]) -> list[dict]:
    sources = list(existing)
    if isinstance(value, (list, tuple)):
        for raw in value:
            item = _source(raw)
            if item is not None and item not in sources:
                sources.append(item)
    return sources[-MAX_SOURCES:]


def _date(value, fallback: str) -> str:
    if isinstance(value, str):
        try:
            datetime.strptime(value.strip(), "%Y-%m-%d")
            return value.strip()
        except ValueError:
            pass
    return fallback


def _metric_key(value: str) -> str:
    return re.sub(r"\s+", "", value).casefold()


def unsupported_metrics(content: str, allowed: str) -> list[str]:
    """Return metric-like claims that do not occur in the authorised text.

    This blocks fabricated project numbers (percentages, latency, QPS, P99)
    while leaving ordinary prose, dates and counts untouched.
    """
    haystack = _metric_key(allowed or "")
    missing = []
    for match in METRIC.finditer(content or ""):
        value = match.group(0)
        if _metric_key(value) not in haystack and value not in missing:
            missing.append(value)
    return missing[:10]


def validate_metrics(content: str, allowed: str) -> None:
    missing = unsupported_metrics(content, allowed)
    if missing:
        raise WikiMetadataError(
            "Wiki 页面包含当前资料和本轮对话中不存在的指标："
            + "、".join(missing)
            + "。请删除或改为资料中的真实数值。"
        )


def parse_metadata(content: str) -> dict:
    data, body = _split(content)
    if data is None:
        return {
            "title": _derive_title(body, ""),
            "summary": _derive_summary(body),
            "tags": [],
            "created_at": None,
            "updated_at": None,
            "sources": [],
        }
    return {
        "title": str(data.get("title") or "").strip()[:200],
        "summary": str(data.get("summary") or "").strip()[:600],
        "tags": _tags(data.get("tags")),
        "created_at": data.get("created_at"),
        "updated_at": data.get("updated_at"),
        "sources": _sources(data.get("sources"), []),
    }


def prepare_page(
    content: str,
    *,
    run: RunMemory | None = None,
    existing: str | None = None,
    fallback_title: str = "",
    today: str | None = None,
) -> str:
    """Validate and normalize a page, adding trusted time and Run sources."""
    if not isinstance(content, str) or not content.strip():
        raise WikiMetadataError("Wiki page content is empty.")
    data, body = _split(content)
    current: dict = {}
    if existing:
        try:
            current = parse_metadata(existing)
        except WikiMetadataError:
            current = {}
    if data is None:
        data = {}
    title = str(data.get("title") or current.get("title") or "").strip()
    if not title:
        title = _derive_title(body, fallback_title)
    if not title:
        raise WikiMetadataError("Wiki page requires a title.")
    summary = str(data.get("summary") or current.get("summary") or "").strip()
    if not summary:
        summary = _derive_summary(body)
    tags = _tags(data.get("tags")) or list(current.get("tags") or [])
    stamp = today or date.today().isoformat()
    created = _date(current.get("created_at"), stamp)
    sources = list(current.get("sources") or [])
    if run is not None:
        item = {"session_id": run.session_id, "run_id": run.run_id}
        if item not in sources:
            sources.append(item)
    if not body.strip():
        raise WikiMetadataError("Wiki page body is empty.")
    metadata = {
        "title": title[:200],
        "summary": summary[:600],
        "tags": tags,
        "created_at": created,
        "updated_at": stamp,
        "sources": sources[-MAX_SOURCES:],
    }
    front = yaml.safe_dump(
        metadata,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
        width=1000,
    )
    return f"---\n{front}---\n\n{body.strip()}\n"


def _page_entry(space: UserWorkspace, path: Path) -> dict:
    relative = path.relative_to(space.root / "wiki").as_posix()
    stat = path.stat()
    try:
        content = path.read_text(encoding="utf8")
        metadata = parse_metadata(content)
        valid = True
    except (OSError, WikiMetadataError, UnicodeDecodeError) as exc:
        log.warning("Wiki page metadata unreadable path=%s error=%s", relative, exc)
        metadata = {
            "title": path.stem,
            "summary": "",
            "tags": [],
            "created_at": None,
            "updated_at": None,
            "sources": [],
        }
        valid = False
    return {
        "path": relative,
        "title": metadata["title"] or path.stem,
        "summary": metadata["summary"],
        "tags": metadata["tags"],
        "updated_at": metadata["updated_at"]
        or date.fromtimestamp(stat.st_mtime).isoformat(),
        "created_at": metadata["created_at"],
        "size": stat.st_size,
        "modified": int(stat.st_mtime),
        "valid": valid,
    }


def _pages(space: UserWorkspace) -> list[dict]:
    root = space.root / "wiki"
    entries = []
    if not root.is_dir():
        return entries
    for current, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = sorted(
            name
            for name in dirs
            if not name.startswith(".")
            and not (Path(current) / name).is_symlink()
        )
        for name in sorted(files):
            path = Path(current) / name
            if path.is_symlink() or not name.endswith(".md") or name == INDEX:
                continue
            relative = path.relative_to(root).as_posix()
            if relative == INDEX:
                continue
            entries.append(_page_entry(space, path))
            if len(entries) >= MAX_PAGES:
                return entries
    return sorted(entries, key=lambda entry: entry["path"])


def _cell(value: str) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ").strip()


def render_index(entries: list[dict]) -> str:
    lines = [
        "# Wiki 索引",
        "",
        "> 本文件由程序根据 wiki/ 下的 Markdown 页面自动生成，请勿手动修改。",
        "",
        "| 页面 | 标题 | 摘要 | 标签 | 更新时间 |",
        "| --- | --- | --- | --- | --- |",
    ]
    for entry in entries:
        lines.append(
            "| [{}]({}) | {} | {} | {} | {} |".format(
                _cell(entry["path"]),
                entry["path"],
                _cell(entry["title"]),
                _cell(entry["summary"]),
                _cell(", ".join(entry["tags"])),
                _cell(entry["updated_at"]),
            )
        )
    if not entries:
        lines.append("| — | 暂无页面 | — | — | — |")
    return "\n".join(lines) + "\n"


def refresh_index(space: UserWorkspace) -> dict:
    """Regenerate wiki/index.md. The caller must hold the user write lock."""
    space.ensure()
    entries = _pages(space)
    result = space.derived_write("wiki/index.md", render_index(entries))
    return {
        "pages": len(entries),
        "version": result["version"],
        "invalid": [entry["path"] for entry in entries if not entry["valid"]],
    }


def list_pages(space: UserWorkspace) -> dict:
    space.ensure()
    entries = _pages(space)
    return {
        "items": [
            {key: value for key, value in entry.items() if key != "modified"}
            for entry in entries
        ],
        "total": len(entries),
    }


def read_page(space: UserWorkspace, relative: str) -> dict:
    """Read a full Wiki page for the user-facing API within the file limit.

    Agent file tools keep their own paginated 6000-character context limit;
    this user-facing read returns the complete page so editing never saves a
    truncated body.
    """
    path = member_path(relative, require_wiki=False)
    content = space.read_full(workspace_path(path))
    metadata = parse_metadata(content["content"])
    return {**content, "path": path, "metadata": metadata}


def save_page(
    space: UserWorkspace,
    relative: str,
    content: str,
    expected_version: str | None,
) -> dict:
    """Create or version-check update one page and refresh the derived index."""
    path = member_path(relative, require_wiki=False)
    target = workspace_path(path)
    existing = None
    if expected_version is not None:
        try:
            existing = space.read(target)["content"]
        except NotFound:
            raise NotFound("Wiki page not found.") from None
    prepared = prepare_page(
        content, existing=existing, fallback_title=Path(path).stem
    )
    if expected_version is None:
        result = space.create(target, prepared)
    else:
        result = space.edit(target, prepared, expected_version)
    index = refresh_index(space)
    return {**result, "path": path, "index": index}


def delete_page(
    space: UserWorkspace, relative: str, expected_version: str | None
) -> dict:
    path = member_path(relative, require_wiki=False)
    space.remove(workspace_path(path), expected_version)
    index = refresh_index(space)
    return {"path": path, "deleted": True, "index": index}


def get_settings(space: UserWorkspace) -> dict:
    return space.preferences()


def set_settings(space: UserWorkspace, auto_save: bool) -> dict:
    values = space.preferences()
    values["wiki_auto_save"] = bool(auto_save)
    return space.set_preferences(values)


def load_page_for_tool(space: UserWorkspace, path: str) -> tuple[str, dict]:
    """Read an existing page from a tool path such as wiki/note.md."""
    relative = member_path(path)
    existing = space.read(workspace_path(relative))["content"]
    return relative, {"content": existing}
