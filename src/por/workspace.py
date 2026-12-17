"""Per-user file workspace with guarded paths, versions and atomic writes.

The workspace is a plain directory tree. Business agents may read ``memory/``
and ``wiki/`` and write only ``wiki/``. Original uploads live in
``documents/`` and are managed by the knowledge asset service; agents reach
them through the RAG tools instead of the generic file tools. Long-term memory
is maintained by :mod:`por.memory` outside the tool layer.
"""

import asyncio
import hashlib
import json
import os
import re
import tempfile
import time
import uuid
from contextlib import asynccontextmanager, suppress
from pathlib import Path, PurePosixPath

from por.config import Settings

READ_ROOTS = ("memory", "wiki")
WRITE_ROOTS = ("wiki",)
STORAGE_ROOTS = ("memory", "wiki", "documents")
PROFILE = "memory/profile.md"
PROGRESS = "memory/progress.md"
PREFERENCES = "settings.json"
TEXT_SUFFIXES = frozenset(
    {
        ".md",
        ".markdown",
        ".txt",
        ".json",
        ".jsonl",
        ".yaml",
        ".yml",
        ".csv",
        ".tsv",
        ".py",
        ".toml",
        ".ini",
        ".log",
    }
)
MAX_DEPTH = 8
LOCK_STALE_SECONDS = 120
_SAFE_USER = re.compile(r"[A-Za-z0-9_-]{1,64}")
_RESERVED = {
    "con",
    "prn",
    "aux",
    "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}


class WorkspaceError(Exception):
    code = "workspace_error"


class PathDenied(WorkspaceError):
    code = "path_denied"


class NotFound(WorkspaceError):
    code = "not_found"


class FileExists(WorkspaceError):
    code = "file_exists"


class VersionConflict(WorkspaceError):
    code = "version_conflict"

    def __init__(self, message, current=None):
        super().__init__(message)
        self.current = current


class TooLarge(WorkspaceError):
    code = "too_large"


class Busy(WorkspaceError):
    code = "busy"


def user_dir(user: str) -> str:
    """Keep simple trusted identities readable and map other strings safely."""
    if _SAFE_USER.fullmatch(user) and user.lower() not in _RESERVED:
        return user
    return "u_" + hashlib.sha256(user.encode()).hexdigest()[:24]


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _acquire_lock(path: Path, token: str, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while True:
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(fd, token.encode())
            finally:
                os.close(fd)
            return
        except FileExistsError:
            with suppress(OSError):
                if time.time() - path.stat().st_mtime > LOCK_STALE_SECONDS:
                    path.unlink()
                    continue
            if time.monotonic() >= deadline:
                raise Busy("Another write is in progress for this user.")
            time.sleep(0.05)


def _release_lock(path: Path, token: str) -> None:
    with suppress(OSError):
        if path.read_text(encoding="utf8") == token:
            path.unlink()


class UserWorkspace:
    def __init__(
        self,
        root: Path,
        *,
        max_bytes: int,
        read_chars: int,
        list_limit: int = 200,
        wiki_auto_save: bool = True,
    ):
        self.root = root
        self.max_bytes = max_bytes
        self.read_chars = read_chars
        self.list_limit = list_limit
        self.wiki_auto_save = wiki_auto_save
        self._write_lock = asyncio.Lock()

    def ensure(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        for name in STORAGE_ROOTS:
            path = self.root / name
            if path.is_symlink():
                raise PathDenied("Workspace directories may not be symbolic links.")
            path.mkdir(exist_ok=True)

    def _parts(self, relative: str, *, allow_root: bool) -> tuple[str, ...]:
        if not isinstance(relative, str):
            raise PathDenied("The path must be a string.")
        text = relative.strip()
        if not text or "\x00" in text:
            raise PathDenied("The path is empty or invalid.")
        if text in (".", "./"):
            if allow_root:
                return ()
            raise PathDenied("A file path is required.")
        if text.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", text):
            raise PathDenied("Absolute paths are not allowed.")
        if "\\" in text:
            raise PathDenied("Use forward slashes in workspace paths.")
        parts = PurePosixPath(text).parts
        if (
            not parts
            or len(parts) > MAX_DEPTH
            or any(part in ("", ".", "..") for part in parts)
        ):
            raise PathDenied("The path must stay inside the user workspace.")
        return parts

    def _inside(self, path: Path) -> bool:
        root = os.path.normcase(str(self.root))
        value = os.path.normcase(str(path))
        return value == root or value.startswith(root + os.sep)

    def resolve(
        self, relative: str, *, write: bool = False, allow_root: bool = False
    ) -> Path:
        parts = self._parts(relative, allow_root=allow_root)
        if not parts:
            return self.root
        top = parts[0]
        if top not in READ_ROOTS:
            raise PathDenied("Business agents may read only memory/ and wiki/.")
        if write and top not in WRITE_ROOTS:
            raise PathDenied("Business agents may write only to wiki/.")
        current = self.root
        for part in parts:
            current = current / part
            if current.is_symlink():
                raise PathDenied("Symbolic links are not allowed.")
        if not self._inside(current.resolve(strict=False)):
            raise PathDenied("The path leaves the user workspace.")
        return current

    def _entry(self, path: Path) -> dict:
        stat = path.stat()
        return dict(
            path=path.relative_to(self.root).as_posix(),
            type="dir" if path.is_dir() else "file",
            size=stat.st_size,
            modified=int(stat.st_mtime),
        )

    def documents(self) -> Path:
        """The private directory owned by the knowledge asset service."""
        self.ensure()
        path = self.root / "documents"
        if path.is_symlink():
            raise PathDenied("The documents directory may not be a symbolic link.")
        return path

    def preferences(self) -> dict:
        self.ensure()
        path = self.root / PREFERENCES
        values = {"wiki_auto_save": self.wiki_auto_save}
        if not path.exists():
            return values
        if path.is_symlink() or path.stat().st_size > 16384:
            raise PathDenied("The user settings file is invalid.")
        try:
            stored = json.loads(path.read_text(encoding="utf8"))
        except (OSError, ValueError):
            return values
        if isinstance(stored, dict) and isinstance(stored.get("wiki_auto_save"), bool):
            values["wiki_auto_save"] = stored["wiki_auto_save"]
        return values

    def set_preferences(self, values: dict) -> dict:
        self.ensure()
        data = json.dumps(values, ensure_ascii=False, sort_keys=True).encode("utf8")
        if len(data) > 16384:
            raise PathDenied("The user settings file is too large.")
        self._atomic(
            self.root / PREFERENCES, data, expected=None, exclusive=False
        )
        return self.preferences()

    def derived_write(self, relative: str, content: str) -> dict:
        """Atomically replace a derived file (the Wiki index) under the write root."""
        self.ensure()
        path = self.resolve(relative, write=True)
        data = self._encode(content)
        version = self._atomic(path, data, expected=None, exclusive=False)
        return dict(
            path=path.relative_to(self.root).as_posix(),
            version=version,
            size=len(data),
        )

    def remove(self, relative: str, expected: str | None = None) -> None:
        """Delete a writable file after an optional SHA-256 version check."""
        self.ensure()
        path = self.resolve(relative, write=True)
        if not path.is_file() or path.is_symlink():
            raise NotFound("The file does not exist.")
        current = digest(path.read_bytes())
        if expected is not None and current != expected:
            raise VersionConflict(
                "The file changed since it was read. Read it again.", current
            )
        try:
            path.unlink()
        except OSError as exc:
            raise WorkspaceError("The file could not be removed.") from exc

    def list(self, relative: str = ".", *, recursive: bool = False) -> dict:
        self.ensure()
        target = self.resolve(relative, allow_root=True)
        if target.is_file():
            return dict(entries=[self._entry(target)], truncated=False)
        if not target.is_dir():
            raise NotFound("The path does not exist.")
        entries = []
        if recursive:
            for current, dirs, files in os.walk(target, followlinks=False):
                if Path(current) == self.root:
                    dirs[:] = [name for name in dirs if name in READ_ROOTS]
                dirs[:] = sorted(
                    name
                    for name in dirs
                    if not name.startswith(".")
                    and not (Path(current) / name).is_symlink()
                )
                for name in dirs + sorted(files):
                    if name.startswith("."):
                        continue
                    entries.append(self._entry(Path(current) / name))
                    if len(entries) > self.list_limit:
                        return dict(
                            entries=entries[: self.list_limit], truncated=True
                        )
        else:
            entries = [
                self._entry(path)
                for path in sorted(target.iterdir())
                if not path.name.startswith(".")
                and not path.is_symlink()
                and (target != self.root or path.name in READ_ROOTS)
            ]
            if len(entries) > self.list_limit:
                return dict(entries=entries[: self.list_limit], truncated=True)
        return dict(entries=entries, truncated=False)

    def search(self, query: str, relative: str = ".", *, limit: int = 20) -> dict:
        self.ensure()
        if not isinstance(query, str) or not query.strip():
            raise PathDenied("The search query is empty.")
        needle = query.strip().casefold()
        target = self.resolve(relative, allow_root=True)
        if target.is_file():
            files = [target]
        elif target.is_dir():
            files = []
            for current, dirs, names in os.walk(target, followlinks=False):
                if Path(current) == self.root:
                    dirs[:] = [name for name in dirs if name in READ_ROOTS]
                dirs[:] = sorted(
                    name
                    for name in dirs
                    if not name.startswith(".")
                    and not (Path(current) / name).is_symlink()
                )
                files.extend(
                    Path(current) / name
                    for name in sorted(names)
                    if not name.startswith(".")
                )
        else:
            raise NotFound("The path does not exist.")
        matches = []
        scanned = 0
        for path in files:
            if path.suffix.lower() not in TEXT_SUFFIXES or path.is_symlink():
                continue
            if path.stat().st_size > self.max_bytes:
                continue
            scanned += 1
            rel = path.relative_to(self.root).as_posix()
            if needle in rel.casefold():
                matches.append(dict(path=rel, line=None, text="文件路径匹配"))
            try:
                text = path.read_text(encoding="utf8", errors="replace")
            except OSError:
                continue
            for number, line in enumerate(text.splitlines(), 1):
                if needle in line.casefold():
                    matches.append(
                        dict(path=rel, line=number, text=line.strip()[:300])
                    )
                    if len(matches) >= limit:
                        return dict(matches=matches, truncated=True, scanned=scanned)
        return dict(matches=matches, truncated=False, scanned=scanned)

    def read(self, relative: str, offset: int = 0, limit: int | None = None) -> dict:
        self.ensure()
        path = self.resolve(relative)
        if not path.is_file():
            raise NotFound("The file does not exist.")
        if path.stat().st_size > self.max_bytes:
            raise TooLarge(f"The file exceeds {self.max_bytes} bytes.")
        data = path.read_bytes()
        if b"\x00" in data[:4096]:
            raise PathDenied("Binary files are not readable as text.")
        try:
            text = data.decode("utf8")
        except UnicodeDecodeError as exc:
            raise WorkspaceError("The file is not valid UTF-8 text.") from exc
        if offset < 0 or offset > len(text):
            raise PathDenied("The offset is outside the file.")
        size = max(1, min(limit or self.read_chars, self.read_chars))
        end = min(offset + size, len(text))
        return dict(
            path=path.relative_to(self.root).as_posix(),
            content=text[offset:end],
            offset=offset,
            total_chars=len(text),
            next_offset=end if end < len(text) else None,
            version=digest(data),
            size=len(data),
        )

    def read_full(self, relative: str) -> dict:
        """Read the complete UTF-8 text of one file within the size limit."""
        self.ensure()
        path = self.resolve(relative)
        if not path.is_file():
            raise NotFound("The file does not exist.")
        if path.stat().st_size > self.max_bytes:
            raise TooLarge(f"The file exceeds {self.max_bytes} bytes.")
        data = path.read_bytes()
        if b"\x00" in data[:4096]:
            raise PathDenied("Binary files are not readable as text.")
        try:
            text = data.decode("utf8")
        except UnicodeDecodeError as exc:
            raise WorkspaceError("The file is not valid UTF-8 text.") from exc
        return dict(
            path=path.relative_to(self.root).as_posix(),
            content=text,
            offset=0,
            total_chars=len(text),
            next_offset=None,
            version=digest(data),
            size=len(data),
        )

    def _atomic(
        self,
        path: Path,
        data: bytes,
        *,
        expected: str | None,
        exclusive: bool,
    ) -> str:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.parent.is_symlink() or path.is_symlink():
            raise PathDenied("Symbolic links are not allowed.")
        current = digest(path.read_bytes()) if path.exists() else None
        if exclusive and current is not None:
            raise FileExists("The file already exists; use edit_file.")
        if not exclusive and expected is not None and current != expected:
            raise VersionConflict(
                "The file changed since it was read. Read it again.", current
            )
        fd, temporary = tempfile.mkstemp(prefix=".tmp-", dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            if exclusive and path.exists():
                raise FileExists("The file already exists; use edit_file.")
            os.replace(temporary, path)
        except BaseException:
            with suppress(OSError):
                os.unlink(temporary)
            raise
        return digest(data)

    def _encode(self, content: str) -> bytes:
        if not isinstance(content, str):
            raise PathDenied("File content must be text.")
        data = content.encode("utf8")
        if len(data) > self.max_bytes:
            raise TooLarge(f"File content exceeds {self.max_bytes} bytes.")
        return data

    def create(self, relative: str, content: str) -> dict:
        self.ensure()
        path = self.resolve(relative, write=True)
        data = self._encode(content)
        version = self._atomic(path, data, expected=None, exclusive=True)
        return dict(
            path=path.relative_to(self.root).as_posix(),
            version=version,
            size=len(data),
        )

    def edit(self, relative: str, content: str, expected: str) -> dict:
        self.ensure()
        path = self.resolve(relative, write=True)
        data = self._encode(content)
        version = self._atomic(path, data, expected=expected, exclusive=False)
        return dict(
            path=path.relative_to(self.root).as_posix(),
            version=version,
            size=len(data),
        )

    def _memory_path(self, name: str) -> Path:
        if name == "profile":
            return self.root / PROFILE
        if name == "progress":
            return self.root / PROGRESS
        raise PathDenied("Unknown memory file.")

    def memory(self) -> dict:
        self.ensure()
        result = {}
        for name, rel in (("profile", PROFILE), ("progress", PROGRESS)):
            path = self.root / rel
            if not path.exists():
                result[name] = dict(text="", version=None, updated_at=None)
                continue
            if path.is_symlink() or path.stat().st_size > self.max_bytes:
                raise PathDenied("A memory file is invalid.")
            data = path.read_bytes()
            result[name] = dict(
                text=data.decode("utf8"),
                version=digest(data),
                updated_at=int(path.stat().st_mtime),
            )
        return result

    def write_memory(
        self, name: str, content: str, expected_version: str | None
    ) -> dict:
        """Replace one memory file after an optimistic version check."""
        self.ensure()
        path = self._memory_path(name)
        data = self._encode(content)
        current = digest(path.read_bytes()) if path.is_file() else None
        if expected_version is None:
            if current is not None:
                raise VersionConflict(
                    "The memory file already exists; read it again.", current
                )
        elif current != expected_version:
            raise VersionConflict(
                "The memory file changed since it was read. Read it again.",
                current,
            )
        version = self._atomic(path, data, expected=None, exclusive=False)
        return dict(version=version, size=len(data))

    def clear_memory(self, name: str, expected_version: str) -> dict:
        """Empty one memory file, leaving the other memory file untouched."""
        self.ensure()
        path = self._memory_path(name)
        if not path.is_file():
            raise NotFound("The memory file does not exist.")
        current = digest(path.read_bytes())
        if current != expected_version:
            raise VersionConflict(
                "The memory file changed since it was read. Read it again.",
                current,
            )
        version = self._atomic(path, b"", expected=None, exclusive=False)
        return dict(version=version, size=0)

    def replace_memory(self, profile: str, progress: str, expected: dict) -> dict:
        self.ensure()
        payload = {
            "profile": self._encode(profile),
            "progress": self._encode(progress),
        }
        for name, data in payload.items():
            path = self.root / (PROFILE if name == "profile" else PROGRESS)
            current = digest(path.read_bytes()) if path.exists() else None
            if current != expected.get(name):
                raise VersionConflict("Memory changed during the update.", current)
        versions = {}
        for name, data in payload.items():
            path = self.root / (PROFILE if name == "profile" else PROGRESS)
            versions[name] = self._atomic(
                path, data, expected=expected.get(name), exclusive=False
            )
        return versions

    @asynccontextmanager
    async def writing(self):
        await asyncio.to_thread(self.ensure)
        async with self._write_lock:
            path = self.root / ".write.lock"
            token = uuid.uuid4().hex
            await asyncio.to_thread(_acquire_lock, path, token, 10)
            try:
                yield
            finally:
                await asyncio.to_thread(_release_lock, path, token)


class Workspace:
    _instances: dict[str, "Workspace"] = {}

    def __init__(self, root: str | Path, *, settings: Settings | None = None):
        self.base = Path(root).expanduser().resolve()
        self.max_bytes = settings.file_max_bytes if settings else 262144
        self.read_chars = settings.file_read_chars if settings else 6000
        self.search_results = settings.file_search_results if settings else 20
        self.list_limit = settings.file_list_limit if settings else 200
        self.wiki_auto_save = settings.wiki_auto_save if settings else True
        self._users: dict[str, UserWorkspace] = {}

    @classmethod
    def get(cls, settings: Settings, root: str | None = None) -> "Workspace":
        base = root or settings.workspace_dir
        key = os.path.normcase(str(Path(base).expanduser().resolve()))
        if key not in cls._instances:
            cls._instances[key] = cls(base, settings=settings)
        return cls._instances[key]

    def user(self, user_id: str) -> UserWorkspace:
        name = user_dir(user_id)
        if name not in self._users:
            self._users[name] = UserWorkspace(
                (self.base / "users" / name).resolve(),
                max_bytes=self.max_bytes,
                read_chars=self.read_chars,
                list_limit=self.list_limit,
                wiki_auto_save=self.wiki_auto_save,
            )
        return self._users[name]
