"""Ingest and manage personal knowledge assets independently of Run evidence.

Documents are owned by the authenticated user; SHA-256 de-duplication is
scoped to one user. Original bytes live in the Phase 02 workspace under
``users/<user_id>/documents/``. Processing status and derived chunks live in
PostgreSQL; the vector index is a secondary, rebuildable representation.
"""

from __future__ import annotations

import json
import logging
import os
import re
import zipfile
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
    ForeignKeyConstraint,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    delete,
    false,
    func,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import DBAPIError, SQLAlchemyError

from por.config import Settings, positive_env
from por.data_platform.storage import LocalStorage
from por.db import engine as database_engine
from por.db import prepare_app_schema
from por.workspace import Workspace, user_dir

DOCUMENT_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$"
USER_ID_PATTERN = r"^[A-Za-z0-9_.-]{1,64}$"
LABEL_PATTERN = r"^[a-z][a-z0-9_-]{0,63}$"
MEDIA_TYPES = {
    "pdf": "application/pdf",
    "md": "text/markdown; charset=utf-8",
    "markdown": "text/markdown; charset=utf-8",
    "json": "application/json",
    "txt": "text/plain; charset=utf-8",
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}
DEFAULT_MAX_BYTES = 20 * 1024 * 1024
STATUS_PENDING = "pending"
STATUS_PROCESSING = "processing"
STATUS_READY = "ready"
STATUS_FAILED = "failed"
STATUS_VALUES = (STATUS_PENDING, STATUS_PROCESSING, STATUS_READY, STATUS_FAILED)

_log = logging.getLogger(__name__)
_http_url = TypeAdapter(HttpUrl)
_schema = MetaData(schema="por_app")
_documents = Table(
    "knowledge_documents",
    _schema,
    Column("document_id", String(128), primary_key=True),
    Column("user_id", String(128)),
    Column("title", String(300), nullable=False),
    Column("category", String(64), nullable=False, server_default="personal"),
    Column("organization", String(200), nullable=False, server_default="personal"),
    Column("data_origin", String(64), nullable=False, server_default="synthetic"),
    Column("file_name", String(255), nullable=False),
    Column("file_type", String(10), nullable=False),
    Column("storage_path", String(37), nullable=False),
    Column("file_size", BigInteger, CheckConstraint("file_size > 0"), nullable=False),
    Column("sha256", String(64), nullable=False),
    Column("source_url", String(2083)),
    Column("metadata", JSONB, nullable=False),
    Column("is_seed", Boolean, nullable=False, server_default=false()),
    Column("processing_status", String(16), nullable=False, server_default="pending"),
    Column("processing_error", String(2000)),
    Column("indexed_version", String(64)),
    Column("parsed_text", Text),
    Column("chunk_count", Integer, nullable=False, server_default="0"),
    Column("indexed_at", DateTime(timezone=True)),
    Column(
        "created_at", DateTime(timezone=True), nullable=False, server_default=func.now()
    ),
    Column(
        "updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()
    ),
    Index("ix_knowledge_documents_user_id", "user_id"),
    Index(
        "uq_knowledge_user_sha256",
        "user_id",
        "sha256",
        unique=True,
        postgresql_where=text("user_id IS NOT NULL"),
    ),
    Index(
        "uq_knowledge_seed_sha256",
        "sha256",
        unique=True,
        postgresql_where=text("user_id IS NULL"),
    ),
)
_chunks = Table(
    "knowledge_chunks",
    _schema,
    Column("chunk_id", String(128), primary_key=True),
    Column(
        "document_id",
        String(128),
        # The schema-qualified target keeps the FK in por_app.
        # SQLAlchemy resolves the string against this MetaData.
        nullable=False,
    ),
    Column("user_id", String(128), nullable=False),
    Column("chunk_index", Integer, nullable=False),
    Column("text", Text, nullable=False),
    Column("token_count", Integer, nullable=False, server_default="0"),
    Column("locator", JSONB, nullable=False),
    Column(
        "created_at", DateTime(timezone=True), nullable=False, server_default=func.now()
    ),
    Index("ix_knowledge_chunks_document_id", "document_id"),
    Index("ix_knowledge_chunks_user_id", "user_id"),
    ForeignKeyConstraint(
        ["document_id"],
        ["por_app.knowledge_documents.document_id"],
        ondelete="CASCADE",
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
    category: str = Field(default="personal", pattern=LABEL_PATTERN)
    organization: str = Field(default="personal", min_length=1, max_length=200)
    data_origin: str = Field(default="synthetic", pattern=LABEL_PATTERN)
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
        elif file_type in {"png", "jpg", "jpeg"}:
            with Image.open(BytesIO(content)) as image:
                image.verify()
        elif file_type in {"docx", "pptx"}:
            with zipfile.ZipFile(BytesIO(content)) as archive:
                names = archive.namelist()
                if "[Content_Types].xml" not in names:
                    raise ValueError("The Office archive is missing its content types.")
                prefix = "word/" if file_type == "docx" else "ppt/"
                if not any(name.startswith(prefix) for name in names):
                    raise ValueError(f"The {file_type} archive has no document body.")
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
        zipfile.BadZipFile,
        Image.DecompressionBombError,
    ) as exc:
        raise DocumentError(f"Content is invalid for a {file_type} file.") from exc


@lru_cache(maxsize=4)
def _prepare(engine: Engine) -> None:
    with engine.begin() as session:
        prepare_app_schema(session)
        _schema.create_all(session)
        # Bring a Phase 02 table up to the personal asset contract. Every
        # statement is idempotent so a shared development database keeps working.
        statements = (
            "ALTER TABLE por_app.knowledge_documents ADD COLUMN IF NOT EXISTS indexed_version VARCHAR(64)",
            # No FK: a tombstone must survive deletion of its parent.
            """CREATE TABLE IF NOT EXISTS por_app.rag_jobs (
                document_id VARCHAR(128) PRIMARY KEY, user_id VARCHAR(128) NOT NULL,
                version VARCHAR(64) NOT NULL, generation VARCHAR(32) NOT NULL,
                action TEXT NOT NULL, attempts INT NOT NULL DEFAULT 0,
                due TIMESTAMPTZ NOT NULL DEFAULT NOW(), digest TEXT, vectors BYTEA
            )""",
            "ALTER TABLE por_app.rag_jobs ADD COLUMN IF NOT EXISTS parse_id TEXT",
            "ALTER TABLE por_app.rag_jobs ADD COLUMN IF NOT EXISTS file_id TEXT",
            """CREATE TABLE IF NOT EXISTS por_app.rag_temp_files (
                file_id VARCHAR(128) PRIMARY KEY,
                document_id VARCHAR(128),
                user_id VARCHAR(128),
                attempts INT NOT NULL DEFAULT 0,
                due TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                cleaned_at TIMESTAMPTZ,
                last_error VARCHAR(300)
            )""",
            "ALTER TABLE por_app.knowledge_documents "
            "ADD COLUMN IF NOT EXISTS user_id VARCHAR(128)",
            "ALTER TABLE por_app.knowledge_documents "
            "ADD COLUMN IF NOT EXISTS processing_status VARCHAR(16) "
            "NOT NULL DEFAULT 'pending'",
            "ALTER TABLE por_app.knowledge_documents "
            "ADD COLUMN IF NOT EXISTS processing_error VARCHAR(2000)",
            "ALTER TABLE por_app.knowledge_documents "
            "ADD COLUMN IF NOT EXISTS parsed_text TEXT",
            "ALTER TABLE por_app.knowledge_documents "
            "ADD COLUMN IF NOT EXISTS chunk_count INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE por_app.knowledge_documents "
            "ADD COLUMN IF NOT EXISTS indexed_at TIMESTAMPTZ",
            "ALTER TABLE por_app.knowledge_documents "
            "DROP CONSTRAINT IF EXISTS knowledge_documents_sha256_key",
            "CREATE INDEX IF NOT EXISTS ix_knowledge_documents_user_id "
            "ON por_app.knowledge_documents (user_id)",
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_knowledge_user_sha256 "
            "ON por_app.knowledge_documents (user_id, sha256) "
            "WHERE user_id IS NOT NULL",
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_knowledge_seed_sha256 "
            "ON por_app.knowledge_documents (sha256) WHERE user_id IS NULL",
        )
        for statement in statements:
            session.execute(text(statement))


def _document(
    db: Connection, document_id: str, user_id: str, *, lock: str | None = None
) -> dict:
    statement = select(_documents).where(
        _documents.c.document_id == document_id,
        _documents.c.user_id == user_id,
    )
    if lock:
        statement = statement.with_for_update(read=lock == "read")
    row = db.execute(statement).mappings().one_or_none()
    if row is None:
        raise DocumentNotFound("Knowledge document not found.")
    return dict(row)


def enqueue(db, owner, doc, version, action="index"):
    db.execute(
        text("""
        INSERT INTO por_app.rag_jobs(document_id,user_id,version,generation,action)
        VALUES(:doc,:owner,:version,:generation,:action)
        ON CONFLICT(document_id) DO UPDATE SET version=excluded.version,
        generation=excluded.generation,action=excluded.action,attempts=0,due=now(),
        digest=null,vectors=null,parse_id=null,file_id=null
    """),
        dict(
            doc=doc, owner=owner, version=version, generation=uuid4().hex, action=action
        ),
    )


class KnowledgeDocuments:
    def __init__(
        self,
        engine: Engine,
        storage: LocalStorage,
        max_bytes: int,
        *,
        settings: Settings | None = None,
        workspace: Workspace | None = None,
        seed_storage: LocalStorage | None = None,
    ):
        self.engine = engine
        self.storage = seed_storage or storage
        self.seed_storage = self.storage
        self.max_bytes = max_bytes
        self.settings = settings
        self.workspace = workspace

    @classmethod
    def from_env(cls, settings: Settings | None = None) -> "KnowledgeDocuments":
        configured = settings or Settings.from_env()
        seed_root = Path(
            os.environ.get("POR_KNOWLEDGE_STORAGE_DIR") or ".knowledge-storage"
        )
        return cls(
            database_engine(),
            LocalStorage(seed_root),
            configured.rag_max_bytes
            if configured.cloud
            else positive_env("POR_KNOWLEDGE_MAX_BYTES", DEFAULT_MAX_BYTES),
            settings=configured,
            workspace=Workspace.get(configured),
        )

    def prepare(self) -> None:
        _prepare(self.engine)

    @property
    def cloud_version(self):
        return (
            self.settings.rag_version if self.settings and self.settings.cloud else None
        )

    def _visible(self, row):
        value = _public(row)
        if (
            value["processing_status"] == STATUS_READY
            and value["indexed_version"] != self.cloud_version
        ):
            value.update(
                processing_status=STATUS_PENDING, chunk_count=0, indexed_at=None
            )
        return value

    def request_index(self, owner, doc, *, backfill=False):
        self.prepare()
        if not self.cloud_version or not self.settings.rag_enabled:
            raise DocumentConflict("Cloud indexing disabled")
        with self.engine.begin() as db:
            row = _document(db, doc, owner, lock="write")
            if row["is_seed"]:
                raise DocumentConflict("Protected seed")
            active = db.scalar(
                text(
                    "SELECT version FROM por_app.rag_jobs WHERE document_id=:doc AND action='index'"
                ),
                {"doc": doc},
            )
            if active == self.cloud_version or (
                backfill
                and self._visible(row)["processing_status"]
                in (STATUS_READY, STATUS_FAILED)
            ):
                return False
            enqueue(db, owner, doc, self.cloud_version)
            db.execute(
                update(_documents)
                .where(_documents.c.document_id == doc)
                .values(
                    processing_status=STATUS_PENDING,
                    processing_error=None,
                    updated_at=func.now(),
                )
            )
            return True

    def storage_for(self, user_id: str | None) -> LocalStorage:
        if user_id is None:
            return self.seed_storage
        if self.workspace is None:
            raise DocumentError("The user workspace is not configured.")
        return LocalStorage(self.workspace.user(user_id).documents())

    def _validate_owner(self, user_id: str | None) -> None:
        if user_id is not None and not re.fullmatch(USER_ID_PATTERN, user_id):
            raise DocumentError("Invalid user identity.")

    def ingest(
        self,
        stream: BinaryIO,
        filename: str,
        fields: DocumentFields,
        *,
        user_id: str | None = None,
        seed_id: str | None = None,
        expected_sha256: str | None = None,
    ) -> dict:
        if (
            not re.fullmatch(r"[^/\\:\x00-\x1f\x7f]{1,255}", filename)
            or filename != filename.strip()
        ):
            raise DocumentError("Provide a file name without path components.")
        self._validate_owner(user_id)
        file_type = Path(filename).suffix.lower().removeprefix(".")
        if file_type == "markdown":
            file_type = "md"
        if file_type not in MEDIA_TYPES:
            raise DocumentError(
                "Supported file types are PDF, DOCX, PPTX, Markdown, JSON, TXT "
                "and images (PNG/JPEG)."
            )
        content = stream.read(self.max_bytes + 1)
        if len(content) > self.max_bytes:
            raise DocumentTooLarge(f"The file exceeds the {self.max_bytes}-byte limit.")
        if not content:
            raise DocumentError("The file is empty.")
        _validate_content(file_type, content)
        digest = sha256(content).hexdigest()
        if seed_id is not None:
            if user_id is not None:
                raise DocumentError("Seed documents cannot be owned by a user.")
            if not re.fullmatch(DOCUMENT_ID_PATTERN, seed_id):
                raise DocumentError("Invalid document ID in the seed manifest.")
            if digest != expected_sha256:
                raise DocumentError(
                    f"SHA-256 mismatch. Expected {expected_sha256}, got {digest}."
                )

        storage = self.storage_for(user_id)
        self.prepare()
        if user_id is not None:
            duplicate = self._find_user_duplicate(user_id, digest)
            if duplicate is not None:
                self._ensure_stored(storage, duplicate, content)
                return {
                    "document_id": duplicate["document_id"],
                    "duplicate": True,
                    "document": duplicate,
                }

        key = uuid4().hex
        document_id = seed_id if seed_id is not None else key
        storage_path = f"{key}.{file_type}"
        statement = (
            insert(_documents)
            .values(
                **fields.model_dump(),
                document_id=document_id,
                user_id=user_id,
                file_name=filename,
                file_type=file_type,
                storage_path=storage_path,
                file_size=len(content),
                sha256=digest,
                is_seed=seed_id is not None,
                processing_status=STATUS_PENDING,
            )
            .on_conflict_do_nothing()
            .returning(_documents)
        )
        stored = False
        duplicate = False
        try:
            with self.engine.begin() as db:
                while True:
                    # The uncommitted row reserves the ID and hash before any file is written.
                    row = db.execute(statement).mappings().one_or_none()
                    if row is not None:
                        storage.write(storage_path, content)
                        stored = True
                        if user_id and self.cloud_version and self.settings.rag_enabled:
                            enqueue(db, user_id, document_id, self.cloud_version)
                        break

                    if user_id is not None:
                        existing = (
                            db.execute(
                                select(_documents)
                                .where(
                                    _documents.c.user_id == user_id,
                                    _documents.c.sha256 == digest,
                                )
                                .with_for_update(read=True)
                            )
                            .mappings()
                            .first()
                        )
                        if existing is not None:
                            row = existing
                            duplicate = True
                            break
                    matches = (
                        db.execute(
                            select(_documents)
                            .where(
                                _documents.c.user_id == user_id
                                if user_id is not None
                                else _documents.c.user_id.is_(None),
                                or_(
                                    _documents.c.document_id == document_id,
                                    _documents.c.sha256 == digest,
                                ),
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
                    storage.remove(storage_path)
                else:
                    _log.warning(
                        "Could not confirm the commit for %s; retained %s.",
                        document_id,
                        storage_path,
                    )
            raise
        if duplicate and not stored:
            self._ensure_stored(storage, dict(row), content)
        return {
            "document_id": row["document_id"],
            "duplicate": duplicate,
            "document": dict(row),
        }

    def _find_user_duplicate(self, user_id: str, digest: str) -> dict | None:
        with self.engine.connect() as db:
            row = (
                db.execute(
                    select(_documents).where(
                        _documents.c.user_id == user_id,
                        _documents.c.sha256 == digest,
                    )
                )
                .mappings()
                .first()
            )
            return dict(row) if row else None

    def _ensure_stored(self, storage: LocalStorage, row: dict, content: bytes) -> None:
        if not storage.exists(row["storage_path"]):
            try:
                storage.write(row["storage_path"], content)
            except OSError as exc:
                raise DocumentError("The original file could not be restored.") from exc

    def list(
        self,
        user_id: str,
        page: int,
        page_size: int,
        *,
        title: str | None,
        category: str | None,
        organization: str | None,
        data_origin: str | None,
    ) -> dict:
        self.prepare()
        filters = [_documents.c.user_id == user_id, _documents.c.is_seed.is_(False)]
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
            "items": [self._visible(row) for row in rows],
            "total": total,
            "page": page,
            "page_size": page_size,
        }

    def get(self, user_id: str, document_id: str) -> dict:
        self.prepare()
        with self.engine.connect() as db:
            return self._visible(_document(db, document_id, user_id))

    def status(self, user_id: str, document_id: str) -> dict:
        row = self.get(user_id, document_id)
        return {
            "document_id": row["document_id"],
            "status": row["processing_status"],
            "error": row["processing_error"],
            "chunk_count": row["chunk_count"],
            "indexed_at": row["indexed_at"],
            "updated_at": row["updated_at"],
        }

    def read_file(self, user_id: str, document_id: str) -> tuple[dict, bytes]:
        self.prepare()
        with self.engine.begin() as db:
            row = _document(db, document_id, user_id, lock="read")
        return row, self.storage_for(user_id).read(row["storage_path"])

    def read_text(
        self, user_id: str, document_id: str, offset: int, limit: int
    ) -> tuple[dict, dict]:
        """Page through the parsed text of a document that finished indexing."""
        self.prepare()
        with self.engine.connect() as db:
            row = _document(db, document_id, user_id)
        text = row.get("parsed_text") or ""
        if row["processing_status"] != STATUS_READY or not text:
            raise DocumentNotFound("The document is not available for reading yet.")
        if offset < 0 or offset > len(text):
            raise DocumentError("The offset is outside the document.")
        end = min(offset + limit, len(text))
        return _public(row), {
            "text": text[offset:end],
            "offset": offset,
            "total_chars": len(text),
            "next_offset": end if end < len(text) else None,
        }

    def mark_processing(self, user_id: str, document_id: str) -> None:
        self.prepare()
        with self.engine.begin() as db:
            _document(db, document_id, user_id, lock="write")
            db.execute(
                update(_documents)
                .where(_documents.c.document_id == document_id)
                .values(
                    processing_status=STATUS_PROCESSING,
                    processing_error=None,
                    updated_at=func.now(),
                )
            )

    def mark_failed(self, user_id: str, document_id: str, error: str) -> None:
        self.prepare()
        with self.engine.begin() as db:
            _document(db, document_id, user_id, lock="write")
            db.execute(
                update(_documents)
                .where(_documents.c.document_id == document_id)
                .values(
                    processing_status=STATUS_FAILED,
                    processing_error=(error or "")[:2000],
                    updated_at=func.now(),
                )
            )

    def save_processed(
        self,
        user_id: str,
        document_id: str,
        parsed_text: str,
        chunks: list[dict],
        *,
        generation: str | None = None,
    ) -> dict:
        self.prepare()
        with self.engine.begin() as db:
            _document(db, document_id, user_id, lock="write")
            if self.cloud_version:
                if (
                    not generation
                    or not db.execute(
                        text("""DELETE FROM por_app.rag_jobs
                    WHERE document_id=:doc AND generation=:generation AND version=:version
                    AND action='index'"""),
                        dict(
                            doc=document_id,
                            generation=generation,
                            version=self.cloud_version,
                        ),
                    ).rowcount
                ):
                    raise DocumentConflict("Stale document task")
            db.execute(delete(_chunks).where(_chunks.c.document_id == document_id))
            if chunks:
                db.execute(
                    insert(_chunks).values(
                        [
                            {
                                "chunk_id": chunk["chunk_id"],
                                "document_id": document_id,
                                "user_id": user_id,
                                "chunk_index": chunk["chunk_index"],
                                "text": chunk["text"],
                                "token_count": chunk.get("token_count", 0),
                                "locator": chunk["locator"],
                            }
                            for chunk in chunks
                        ]
                    )
                )
            db.execute(
                update(_documents)
                .where(_documents.c.document_id == document_id)
                .values(
                    processing_status=STATUS_READY,
                    indexed_version=self.cloud_version,
                    processing_error=None,
                    parsed_text=parsed_text,
                    chunk_count=len(chunks),
                    indexed_at=func.now(),
                    updated_at=func.now(),
                )
            )
        return self.status(user_id, document_id)

    def delete(self, user_id: str, document_id: str) -> dict:
        self.prepare()
        storage = self.storage_for(user_id)
        path = ""
        backup = b""
        try:
            with self.engine.begin() as db:
                row = _document(db, document_id, user_id, lock="write")
                if row["is_seed"]:
                    raise DocumentConflict(
                        "Seed documents are protected by the frozen benchmark."
                    )
                active = db.scalar(
                    text("SELECT version FROM por_app.rag_jobs WHERE document_id=:doc"),
                    {"doc": document_id},
                )
                version = active or row["indexed_version"]
                if version:
                    enqueue(db, user_id, document_id, version, "delete")
                path = row["storage_path"]
                db.execute(
                    delete(_documents).where(_documents.c.document_id == document_id)
                )
                # Keep a copy until commit so a rejected delete preserves both the row and its bytes.
                try:
                    backup = storage.read(path)
                    storage.remove(path)
                except OSError as exc:
                    _log.warning(
                        "Original file cleanup failed document=%s error=%s",
                        document_id,
                        type(exc).__name__,
                    )
        except SQLAlchemyError:
            if backup:
                try:
                    storage.write(path, backup)
                except OSError:
                    _log.error("Could not restore %s after a failed delete.", path)
            raise
        return row

    def chunks_for(self, user_id: str, document_id: str) -> list[dict]:
        self.prepare()
        with self.engine.connect() as db:
            _document(db, document_id, user_id)
            rows = (
                db.execute(
                    select(_chunks)
                    .where(_chunks.c.document_id == document_id)
                    .order_by(_chunks.c.chunk_index)
                )
                .mappings()
                .all()
            )
            return [dict(row) for row in rows]

    def chunk(self, user_id: str, document_id: str, chunk_id: str) -> dict:
        self.prepare()
        with self.engine.connect() as db:
            _document(db, document_id, user_id)
            row = (
                db.execute(
                    select(_chunks).where(
                        _chunks.c.chunk_id == chunk_id,
                        _chunks.c.document_id == document_id,
                    )
                )
                .mappings()
                .first()
            )
            if row is None:
                raise DocumentNotFound("Knowledge chunk not found.")
            return dict(row)

    def ready_documents(self, user_id: str, document_ids: list[str]) -> dict[str, dict]:
        if not document_ids:
            return {}
        self.prepare()
        with self.engine.connect() as db:
            rows = (
                db.execute(
                    select(_documents).where(
                        _documents.c.user_id == user_id,
                        _documents.c.processing_status == STATUS_READY,
                        _documents.c.document_id.in_(document_ids),
                        _documents.c.indexed_version == self.cloud_version,
                    )
                )
                .mappings()
                .all()
            )
            return {row["document_id"]: dict(row) for row in rows}

    def chunk_rows(self, chunk_ids: list[str]) -> dict[str, dict]:
        if not chunk_ids:
            return {}
        self.prepare()
        with self.engine.connect() as db:
            rows = (
                db.execute(select(_chunks).where(_chunks.c.chunk_id.in_(chunk_ids)))
                .mappings()
                .all()
            )
            return {row["chunk_id"]: dict(row) for row in rows}

    def all_chunk_ids(self, user_id: str) -> set[str]:
        self.prepare()
        with self.engine.connect() as db:
            return set(
                db.scalars(
                    select(_chunks.c.chunk_id).where(_chunks.c.user_id == user_id)
                ).all()
            )

    def count_ready(self, user_id: str) -> int:
        self.prepare()
        with self.engine.connect() as db:
            return int(
                db.scalar(
                    select(func.count())
                    .select_from(_documents)
                    .where(
                        _documents.c.user_id == user_id,
                        _documents.c.processing_status == STATUS_READY,
                    )
                )
                or 0
            )

    def user_storage_path(self, user_id: str) -> Path:
        return self.storage_for(user_id).root

    def workspace_name(self, user_id: str) -> str:
        return user_dir(user_id)


def _public(row) -> dict:
    value = dict(row)
    value.pop("parsed_text", None)
    return value
