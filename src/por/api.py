"""FastAPI application for replay-based research."""

from uuid import UUID

from fastapi import FastAPI, HTTPException, status

from por.config import ConfigurationError, Settings
from por.runtime import (
    ResearchFailed,
    ResearchRequest,
    RunRecord,
    load_run,
    run_research,
)

app = FastAPI(title="Public Opinion Research V2")


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/runs", status_code=status.HTTP_201_CREATED)
async def create_run(request: ResearchRequest) -> RunRecord:
    try:
        return await run_research(request, Settings.from_env())
    except ConfigurationError as exc:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except ResearchFailed as exc:
        record = exc.record
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY,
            detail={
                "run_id": str(record.id),
                "error": record.error.model_dump() if record.error else None,
            },
        ) from exc


@app.get("/runs/{run_id}")
def get_run(run_id: UUID) -> RunRecord:
    try:
        return load_run(run_id, Settings.from_env())
    except ConfigurationError as exc:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Run not found.") from exc
