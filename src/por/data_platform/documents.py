"""Ingest and manage original documents independently of Run evidence."""

import json
import logging
import os
import re
from functools import lru_cache
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from typing import BinaryIO
from uuid import uuid4

from PIL import Image
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, TypeAdapter, field_validator
from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    MetaData,
    String,
    Table,
    delete,
    false,
    func,
    or_,
    select,
)
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import DBAPIError, SQLAlchemyError

from por.config import positive_env
from por.data_platform.storage import LocalStorage
from por.db import engine as database_engine
from por.db import prepare_app_schema

DOCUMENT_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$"
LABEL_PATTERN = r"^[a-z][a-z0-9_-]{0,63}$"
MEDIA_TYPES = {
    "pdf": "application/pdf",
    "md": "text/markdown; charset=utf-8",
    "json": "application/json",
    "txt": "text/plain; charset=utf-8",
    "png": "image/png",
}
DEFAULT_MAX_BYTES = 20 * 1024 * 1024

_log = logging.getLogger(__name__)
_http_url = TypeAdapter(HttpUrl)
_schema = MetaData(schema="por_app")
_documents = Table(
    "knowledge_documents",
    _schema,
    Column("document_id", String(128), primary_key=True),
    Column("title", String(300), nullable=False),
    Column("category", String(64), nullable=False),
    Column("organization", String(200), nullable=False),
    Column("data_origin", String(64), nullable=False),
    Column("file_name", String(255), nullable=False),
    Column("file_type", String(4), nullable=False),
    Column("storage_path", String(37), nullable=False),
    Column("file_size", BigInteger, CheckConstraint("file_size > 0"), nullable=False),
    Column("sha256", String(64), unique=True, nullable=False),
    Column("source_url", String(2083)),
    Column("metadata", JSONB, nullable=False),
    Column("is_seed", Boolean, nullable=False, server_default=false()),
    Column(
        "created_at", DateTime(timezone=True), nullable=False, server_default=func.now()
    ),
    Column(
        "updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()
    ),
)


class DocumentError(ValueError):
    pass


class DocumentTooLarge(DocumentError):
    pass


class DocumentNotFound(DocumentError):
    pass


class DocumentConflict(DocumentError):
    pass


class DocumentFields(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    title: str = Field(min_length=1, max_length=300)
    category: str = Field(pattern=LABEL_PATTERN)
    organization: str = Field(min_length=1, max_length=200)
    data_origin: str = Field(pattern=LABEL_PATTERN)
    source_url: str | None = None
    metadata: dict = Field(default_factory=dict)

    @field_validator("title", "organization")
    @classmethod
    def single_line(cls, value: str) -> str:
        if re.search(r"[\x00-\x1f\x7f]", value):
            raise ValueError("Control characters are unsupported.")
        value.encode("utf-8")
        return value

    @field_validator("source_url")
    @classmethod
    def web_url(cls, value: str | None) -> str | None:
        if value is not None:
            cls.single_line(value)
            _http_url.validate_python(value)
        return value

    @field_validator("metadata")
    @classmethod
    def json_object(cls, value: dict) -> dict:
        try:
            # PostgreSQL JSONB requires finite numbers and valid Unicode without U+0000.
            encoded = json.dumps(value, ensure_ascii=False, allow_nan=False)
            encoded.encode("utf-8")
            if re.search(r"(?<!\\)(?:\\\\)*\\u0000", encoded):
                raise ValueError("Metadata contains a NUL character.")
        except (ValueError, RecursionError) as exc:
            raise ValueError(
                "Metadata must be a JSON object supported by PostgreSQL."
            ) from exc
        return value


def _invalid_constant(value: str):
    raise ValueError(f"Invalid JSON constant {value}.")


def _validate_content(file_type: str, content: bytes) -> None:
    try:
        if file_type == "pdf":
            if not re.match(
                rb"%PDF-[0-9]\.[0-9]\b", content
            ) or not content.rstrip().endswith(b"%%EOF"):
                raise ValueError("Invalid PDF header or end marker.")
        elif file_type == "png":
            with Image.open(BytesIO(content), formats=["PNG"]) as image:
                image.verify()
        else:
            decoded = content.decode("utf-8-sig")
            if file_type == "json":
                json.loads(decoded, parse_constant=_invalid_constant)
            elif re.search(r"[\x00-\x08\x0b\x0e-\x1f\x7f]", decoded):
                raise ValueError("Invalid text control character.")
    except (
        OSError,
        ValueError,
        SyntaxError,
        RecursionError,
        Image.DecompressionBombError,
    ) as exc:
        raise DocumentError(f"Content is invalid for a {file_type} file.") from exc


@lru_cache(maxsize=4)
def _prepare(engine: Engine) -> None:
    with engine.begin() as session:
        prepare_app_schema(session)
        _schema.create_all(session)


def _document(db: Connection, document_id: str, *, lock: str | None = None) -> dict:
    statement = select(_documents).where(_documents.c.document_id == document_id)
    if lock:
        statement = statement.with_for_update(read=lock == "read")
    row = db.execute(statement).mappings().one_or_none()
    if row is None:
        raise DocumentNotFound("Knowledge document not found.")
    return dict(row)


class KnowledgeDocuments:
    def __init__(self, engine: Engine, storage: LocalStorage, max_bytes: int):
        self.engine = engine
        self.storage = storage
        self.max_bytes = max_bytes

    @classmethod
    def from_env(cls) -> "KnowledgeDocuments":
        return cls(
            database_engine(),
            LocalStorage(
                Path(
                    os.environ.get("POR_KNOWLEDGE_STORAGE_DIR") or ".knowledge-storage"
                )
            ),
            positive_env("POR_KNOWLEDGE_MAX_BYTES", DEFAULT_MAX_BYTES),
        )

    def prepare(self) -> None:
        _prepare(self.engine)

    def ingest(
        self,
        stream: BinaryIO,
        filename: str,
        fields: DocumentFields,
        *,
        seed_id: str | None = None,
        expected_sha256: str | None = None,
    ) -> dict:
        if (
            not re.fullmatch(r"[^/\\:\x00-\x1f\x7f]{1,255}", filename)
            or filename != filename.strip()
        ):
            raise DocumentError("Provide a file name without path components.")
        file_type = Path(filename).suffix.lower().removeprefix(".")
        if file_type == "markdown":
            file_type = "md"
        if file_type not in MEDIA_TYPES:
            raise DocumentError(
                "Supported file types are PDF, Markdown, JSON, TXT and PNG."
            )
        content = stream.read(self.max_bytes + 1)
        if len(content) > self.max_bytes:
            raise DocumentTooLarge(f"The file exceeds the {self.max_bytes}-byte limit.")
        if not content:
            raise DocumentError("The file is empty.")
        _validate_content(file_type, content)
        digest = sha256(content).hexdigest()
        if seed_id is not None:
            if not re.fullmatch(DOCUMENT_ID_PATTERN, seed_id):
                raise DocumentError("Invalid document ID in the seed manifest.")
            if digest != expected_sha256:
                raise DocumentError(
                    f"SHA-256 mismatch. Expected {expected_sha256}, got {digest}."
                )

        key = uuid4().hex
        document_id = seed_id if seed_id is not None else key
        storage_path = f"{key}.{file_type}"
        statement = (
            insert(_documents)
            .values(
                **fields.model_dump(),
                document_id=document_id,
                file_name=filename,
                file_type=file_type,
                storage_path=storage_path,
                file_size=len(content),
                sha256=digest,
                is_seed=seed_id is not None,
            )
            .on_conflict_do_nothing()
            .returning(_documents)
        )
        self.prepare()
        stored = False
        duplicate = False
        try:
            with self.engine.begin() as db:
                while True:
                    # The uncommitted row reserves the ID and hash before any file is written.
                    row = db.execute(statement).mappings().one_or_none()
                    if row is not None:
                        self.storage.write(storage_path, content)
                        stored = True
                        break

                    matches = (
                        db.execute(
                            select(_documents)
                            .where(
                                or_(
                                    _documents.c.document_id == document_id,
                                    _documents.c.sha256 == digest,
                                )
                            )
                            .with_for_update(read=True)
                        )
                        .mappings()
                        .all()
                    )
                    if any(
                        hit["document_id"] == document_id and hit["sha256"] != digest
                        for hit in matches
                    ):
                        raise DocumentConflict(
                            f"Document ID {document_id} already has a different SHA-256."
                        )
                    if matches:
                        row = matches[0]
                        if seed_id is not None and row["document_id"] != seed_id:
                            raise DocumentConflict(
                                f"SHA-256 belongs to {row['document_id']}; the seed requires ID {seed_id}."
                            )
                        duplicate = True
                        break
                    # A concurrent delete can remove the conflicting row before this SELECT.
        except DBAPIError as exc:
            if stored:
                sqlstate = getattr(exc.orig, "sqlstate", None)
                if (
                    sqlstate
                    and not sqlstate.startswith("08")
                    and not exc.connection_invalidated
                ):
                    self.storage.remove(storage_path)
                else:
                    _log.warning(
                        "Could not confirm the commit for %s; retained %s.",
                        document_id,
                        storage_path,
                    )
            raise
        return {
            "document_id": row["document_id"],
            "duplicate": duplicate,
            "document": dict(row),
        }

    def list(
        self,
        page: int,
        page_size: int,
        *,
        title: str | None,
        category: str | None,
        organization: str | None,
        data_origin: str | None,
    ) -> dict:
        self.prepare()
        filters = []
        if title is not None:
            filters.append(_documents.c.title.icontains(title, autoescape=True))
        if category is not None:
            filters.append(_documents.c.category == category)
        if organization is not None:
            filters.append(
                _documents.c.organization.icontains(organization, autoescape=True)
            )
        if data_origin is not None:
            filters.append(_documents.c.data_origin == data_origin)
        with self.engine.connect().execution_options(
            isolation_level="REPEATABLE READ"
        ) as db:
            total = db.scalar(
                select(func.count()).select_from(_documents).where(*filters)
            )
            rows = (
                db.execute(
                    select(_documents)
                    .where(*filters)
                    .order_by(_documents.c.created_at.desc(), _documents.c.document_id)
                    .limit(page_size)
                    .offset((page - 1) * page_size)
                )
                .mappings()
                .all()
            )
        return {
            "items": [dict(row) for row in rows],
            "total": total,
            "page": page,
            "page_size": page_size,
        }

    def get(self, document_id: str) -> dict:
        self.prepare()
        with self.engine.connect() as db:
            return _document(db, document_id)

    def read_file(self, document_id: str) -> tuple[dict, bytes]:
        self.prepare()
        with self.engine.begin() as db:
            row = _document(db, document_id, lock="read")
            return row, self.storage.read(row["storage_path"])

    def delete(self, document_id: str) -> None:
        self.prepare()
        removed = False
        try:
            with self.engine.begin() as db:
                row = _document(db, document_id, lock="write")
                if row["is_seed"]:
                    raise DocumentConflict(
                        "Seed documents are protected by the frozen benchmark."
                    )
                path = row["storage_path"]
                db.execute(
                    delete(_documents).where(_documents.c.document_id == document_id)
                )
                # Keep a copy until commit so a rejected delete preserves both the row and its bytes.
                backup = self.storage.read(path)
                self.storage.remove(path)
                removed = True
        except SQLAlchemyError:
            if removed:
                self.storage.write(path, backup)
            raise
