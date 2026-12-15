"""FastAPI endpoints for the shared knowledge library."""

import json
from typing import Annotated
from urllib.parse import quote

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Path,
    Query,
    Response,
    UploadFile,
)
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from por.data_platform.documents import (
    DOCUMENT_ID_PATTERN,
    LABEL_PATTERN,
    MEDIA_TYPES,
    DocumentConflict,
    DocumentError,
    DocumentFields,
    DocumentNotFound,
    DocumentTooLarge,
    KnowledgeDocuments,
)
from por.data_platform.storage import StorageError

router = APIRouter(prefix="/knowledge/documents", tags=["knowledge"])
Library = Annotated[KnowledgeDocuments, Depends(KnowledgeDocuments.from_env)]
DocumentId = Annotated[str, Path(pattern=DOCUMENT_ID_PATTERN)]


async def document_error(_request, error: DocumentError):
    status = {DocumentNotFound: 404, DocumentConflict: 409, DocumentTooLarge: 413}
    return JSONResponse({"detail": str(error)}, status.get(type(error), 422))


async def storage_error(_request, error: StorageError):
    return JSONResponse({"detail": str(error)}, 503)


@router.post("", status_code=201, responses={200: {"description": "Existing document"}})
def upload_document(
    library: Library,
    response: Response,
    file: Annotated[UploadFile, File()],
    title: Annotated[str, Form()],
    category: Annotated[str, Form()],
    organization: Annotated[str, Form()],
    data_origin: Annotated[str, Form()],
    source_url: Annotated[str | None, Form()] = None,
    metadata: Annotated[str, Form()] = "{}",
) -> dict:
    try:
        extra = json.loads(metadata)
    except (ValueError, RecursionError) as exc:
        raise DocumentError("Metadata must be a JSON object.") from exc
    try:
        fields = DocumentFields(
            title=title,
            category=category,
            organization=organization,
            data_origin=data_origin,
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
    result = library.ingest(file.file, file.filename or "", fields)
    if result["duplicate"]:
        response.status_code = 200
    response.headers["Location"] = f"{router.prefix}/{result['document_id']}"
    return result


@router.get("")
def list_documents(
    library: Library,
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
        page,
        page_size,
        title=title,
        category=category,
        organization=organization,
        data_origin=data_origin,
    )


@router.get("/{document_id}")
def get_document(document_id: DocumentId, library: Library) -> dict:
    return library.get(document_id)


@router.get("/{document_id}/file", response_class=Response)
def get_file(document_id: DocumentId, library: Library) -> Response:
    row, content = library.read_file(document_id)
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
def delete_document(document_id: DocumentId, library: Library) -> Response:
    library.delete(document_id)
    return Response(status_code=204)
