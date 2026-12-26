"""FastAPI endpoints for each user's personal knowledge library."""

import json
import logging
from pathlib import Path
from typing import Annotated
from urllib.parse import quote

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Response,
    UploadFile,
)
from fastapi import Path as PathParam
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from por.auth import trusted_owner
from por.config import Settings
from por.data_platform.documents import (
    DOCUMENT_ID_PATTERN,
    LABEL_PATTERN,
    MEDIA_TYPES,
    STATUS_PROCESSING,
    DocumentConflict,
    DocumentError,
    DocumentFields,
    DocumentNotFound,
    DocumentTooLarge,
    KnowledgeDocuments,
)
from por.data_platform.storage import StorageError

log = logging.getLogger(__name__)
router = APIRouter(prefix="/knowledge/documents", tags=["knowledge"])
Library = Annotated[KnowledgeDocuments, Depends(KnowledgeDocuments.from_env)]
Owner = Annotated[str, Depends(trusted_owner)]
DocumentId = Annotated[str, PathParam(pattern=DOCUMENT_ID_PATTERN)]


async def document_error(_request, error: DocumentError):
    status = {DocumentNotFound: 404, DocumentConflict: 409, DocumentTooLarge: 413}
    return JSONResponse({"detail": str(error)}, status.get(type(error), 422))


async def storage_error(_request, error: StorageError):
    return JSONResponse({"detail": str(error)}, 503)


def _process(library: KnowledgeDocuments, owner: str, document_id: str) -> dict:
    """Run the real pipeline synchronously and return the authoritative row."""
    settings = library.settings or Settings.from_env()
    if not settings.rag_enabled or settings.cloud:
        return library.get(owner, document_id)

    from por.rag.service import DocumentProcessingError
    from por.rag.service import process_document as run_pipeline

    try:
        run_pipeline(settings, owner, document_id, library=library)
    except DocumentProcessingError as exc:
        log.warning(
            "Document processing failed owner=%s document=%s error=%s",
            owner,
            document_id,
            exc,
        )
    return library.get(owner, document_id)


@router.post("", status_code=201, responses={200: {"description": "Existing document"}})
def upload_document(
    library: Library,
    owner: Owner,
    response: Response,
    file: Annotated[UploadFile, File()],
    title: Annotated[str | None, Form()] = None,
    source_url: Annotated[str | None, Form()] = None,
    metadata: Annotated[str, Form()] = "{}",
) -> dict:
    try:
        extra = json.loads(metadata)
    except (ValueError, RecursionError) as exc:
        raise DocumentError("Metadata must be a JSON object.") from exc
    name = file.filename or ""
    default_title = Path(name).stem.strip()[:300] or "未命名资料"
    try:
        fields = DocumentFields(
            title=(title or "").strip() or default_title,
            source_url=source_url,
            metadata=extra,
        )
    except ValidationError as exc:
        raise HTTPException(
            422,
            exc.errors(include_url=False, include_context=False, include_input=False),
        ) from exc
    if file.size is not None and file.size > library.max_bytes:
        raise DocumentTooLarge(f"The file exceeds the {library.max_bytes}-byte limit.")
    result = library.ingest(file.file, name, fields, user_id=owner)
    if result["duplicate"]:
        response.status_code = 200
        result["document"] = library.get(owner, result["document_id"])
    else:
        result["document"] = _process(library, owner, result["document_id"])
    response.headers["Location"] = f"{router.prefix}/{result['document_id']}"
    return result


@router.get("")
def list_documents(
    library: Library,
    owner: Owner,
    page: Annotated[int, Query(ge=1, le=1_000_000_000)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    title: Annotated[str | None, Query(pattern=r"^[^\x00-\x1f\x7f]{1,300}$")] = None,
    category: Annotated[str | None, Query(pattern=LABEL_PATTERN)] = None,
    organization: Annotated[
        str | None, Query(pattern=r"^[^\x00-\x1f\x7f]{1,200}$")
    ] = None,
    data_origin: Annotated[str | None, Query(pattern=LABEL_PATTERN)] = None,
) -> dict:
    return library.list(
        owner,
        page,
        page_size,
        title=title,
        category=category,
        organization=organization,
        data_origin=data_origin,
    )


@router.get("/{document_id}")
def get_document(document_id: DocumentId, library: Library, owner: Owner) -> dict:
    return library.get(owner, document_id)


@router.get("/{document_id}/status")
def get_status(document_id: DocumentId, library: Library, owner: Owner) -> dict:
    return library.status(owner, document_id)


@router.post("/{document_id}/reprocess")
def reprocess_document(document_id: DocumentId, library: Library, owner: Owner) -> dict:
    row = library.get(owner, document_id)
    if row["is_seed"]:
        raise DocumentConflict("Seed documents are protected by the frozen benchmark.")
    if row["processing_status"] == STATUS_PROCESSING:
        raise DocumentConflict("The document is already being processed.")
    if not (library.settings or Settings.from_env()).rag_enabled:
        raise HTTPException(503, "RAG is disabled.")
    if (library.settings or Settings.from_env()).cloud:
        library.request_index(owner, document_id)
        return library.get(owner, document_id)
    result = _process(library, owner, document_id)
    return result


@router.get("/{document_id}/file", response_class=Response)
def get_file(document_id: DocumentId, library: Library, owner: Owner) -> Response:
    row, content = library.read_file(owner, document_id)
    name = quote(row["file_name"], safe="")
    return Response(
        content,
        media_type=MEDIA_TYPES[row["file_type"]],
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{name}",
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.delete("/{document_id}", status_code=204, response_class=Response)
def delete_document(
    document_id: DocumentId, library: Library, owner: Owner
) -> Response:
    library.delete(owner, document_id)
    settings = library.settings or Settings.from_env()
    if not settings.rag_enabled or settings.cloud:
        return Response(status_code=204)
    try:
        from por.rag.service import delete_document_index

        delete_document_index(
            library.settings or Settings.from_env(), owner, document_id
        )
    except Exception as exc:
        # PostgreSQL is authoritative. Search re-validates status, so stale
        # vectors are never returned; the cleanup script can remove them.
        log.warning(
            "Vector cleanup failed owner=%s document=%s error=%s",
            owner,
            document_id,
            type(exc).__name__,
        )
    return Response(status_code=204)
