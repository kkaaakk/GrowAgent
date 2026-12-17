"""Local storage for original knowledge files."""

import re
from pathlib import Path


class StorageError(OSError):
    pass


class LocalStorage:
    def __init__(self, root: Path):
        self.root = root.resolve()

    def _path(self, name: str) -> Path:
        if not re.fullmatch(
            r"[0-9a-f]{32}\.(pdf|md|markdown|json|txt|png|jpe?g|docx|pptx)", name
        ):
            raise StorageError("Invalid knowledge file storage path.")
        path = self.root / name
        if path.is_symlink():
            raise StorageError("Invalid knowledge file storage path.")
        return path

    def write(self, name: str, content: bytes) -> None:
        path = self._path(name)
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            stream = path.open("xb")
            try:
                with stream:
                    stream.write(content)
            except OSError:
                path.unlink()
                raise
        except OSError as exc:
            raise StorageError(
                f"Could not write the original file. {exc.strerror}"
            ) from exc

    def read(self, name: str) -> bytes:
        path = self._path(name)
        try:
            return path.read_bytes()
        except OSError as exc:
            raise StorageError(
                f"Could not read the original file. {exc.strerror}"
            ) from exc

    def exists(self, name: str) -> bool:
        return self._path(name).is_file()

    def remove(self, name: str) -> None:
        path = self._path(name)
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            raise StorageError(
                f"Could not remove the original file. {exc.strerror}"
            ) from exc
