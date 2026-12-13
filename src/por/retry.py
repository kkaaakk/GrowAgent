"""Run-scoped, journal-directed retries on DBOS 3.3.0."""

from dbos import error as dbos_error
from sqlalchemy import insert, select
from sqlalchemy.exc import SQLAlchemyError

from por import events, runs
from por.config import database_url


class RetryUnavailable(RuntimeError):
    """The durable retry intent can be reconciled by repeating its key."""


def recovery_cut(row, journal: list[dict]) -> tuple[int, dict]:
    """Keep a safe prefix and choose only a cut derived from this Workflow's stages."""
    steps = sorted(journal, key=lambda step: step["function_id"])
    finish = next(
        (
            step["function_id"]
            for step in steps
            if step["function_name"] == "por.finish"
        ),
        None,
    )
    before_finish = [
        step for step in steps if finish is None or step["function_id"] < finish
    ]
    success = {
        step["function_name"]: step["function_id"]
        for step in before_finish
        if step.get("error") is None
    }
    tail = (
        finish if finish is not None else (steps[-1]["function_id"] + 1 if steps else 1)
    )

    if "por.research_result" in success:
        # Keep generated Markdown as well when cancellation won the delivery lock.
        cut = (
            tail
            if "por.generate_report" in success
            else success["por.research_result"] + 1
        )
    elif "por.lock_brief" in success:
        cut = success["por.lock_brief"] + 1
        for step in before_finish:
            if step["function_id"] < cut:
                continue
            if step["function_id"] != cut or step.get("error") is not None:
                break
            cut += 1
        if cut == tail and row["phase"] == "failed" and "_model_call_step" in success:
            # Research can reject the Manager's last output outside a native model step.
            cut = max(success["por.lock_brief"] + 1, success["_model_call_step"])
    else:
        cut = next(
            (
                step["function_id"]
                for step in before_finish
                if step.get("error") is not None
            ),
            tail,
        )
        waiting = success.get("por.open_interaction")
        phase = row["stopped_phase"] or row["phase"]
        if waiting is not None and phase in {
            "awaiting_clarification",
            "awaiting_approval",
        }:
            # Reopen a wait when its only message was cancellation or it had no decision.
            decision = any(
                step["function_id"] > waiting
                and step.get("error") is None
                and isinstance(step.get("output"), dict)
                and step["output"].get("kind") in {"approval", "clarification"}
                for step in before_finish
            )
            if not decision:
                cut = min(cut, waiting)

    keep = {
        field: step in success and success[step] < cut
        for field, step in (
            ("image_context", "por.image_ready"),
            ("brief", "por.lock_brief"),
            ("research", "por.research_result"),
        )
    }
    if keep["research"]:
        phase = "report"
    elif keep["brief"]:
        phase = "research"
    elif (
        "por.image_started" in success
        and success["por.image_started"] < cut
        and not keep["image_context"]
    ):
        phase = "understanding_images"
    else:
        phase = "planning" if success.get("por.begin", cut) < cut else "queued"
    return cut, {**keep, "phase": phase}


def _native(run_id: str):
    return runs.client().retrieve_workflow(run_id).get_status()


def _prepare(run_id: str, owner: str, key: str) -> bool:
    attempts = runs._retries
    with runs.engine().begin() as db:
        row = runs._row(db, run_id, owner=owner, lock=True)
        existing = (
            db.execute(
                select(attempts).where(
                    attempts.c.run_id == run_id, attempts.c.key == key
                )
            )
            .mappings()
            .one_or_none()
        )
        if existing is not None:
            return not existing["activated"]
        if row["retry_key"]:
            raise runs.RunConflict(
                "A different retry is pending. Repeat its Idempotency-Key."
            )
        native = _native(run_id)
        if native.status not in runs.NATIVE_TERMINAL or runs.project_status(
            row, native.status
        ) not in {"failed", "cancelled", "interrupted"}:
            raise runs.RunConflict("Retry requires a terminal failed or cancelled Run.")
        if native.app_version != runs.VERSION:
            raise runs.RunConflict(
                "This Run uses a different Workflow application version."
            )
        if (row["error"] or {}).get("kind") in {
            "CallLimitReached",
            "TokenLimitReached",
        }:
            raise runs.RunConflict("The Run's cumulative budget is already exhausted.")
        cut, keep = recovery_cut(row, runs.client().list_workflow_steps(run_id))
        db.execute(
            insert(attempts).values(
                run_id=run_id,
                key=key,
                native_status=native.status,
                completed_at=native.completed_at,
                start_step=cut,
                keep=keep,
            )
        )
        runs._write(db, run_id, retry_key=key)
        events.append(
            db,
            run_id,
            row["generation"],
            "retry_requested",
            next_generation=row["generation"] + 1,
        )
    return True


def _rewind(run_id: str, start_step: int) -> None:
    # In 3.3.0 the client passes [] to the native rewind command's datasource list.
    # Match DBOS's order: clear the registered datasource suffix before rewinding the system journal.
    runs.datasource(database_url())._delete_checkpoints(run_id, start_step)
    runs.client().rewind_workflow(
        run_id,
        start_step=start_step,
        application_version=runs.VERSION,
        queue_name=runs.QUEUE,
    )


def retry(run_id: str, owner: str, key: str) -> None:
    if not _prepare(run_id, owner, key):
        return
    attempts = runs._retries
    try:
        with runs.engine().begin() as db:
            row = runs._row(db, run_id, owner=owner, lock=True)
            if row["retry_key"] != key:
                return  # The native worker already applied the intent.
            intent = (
                db.execute(
                    select(attempts).where(
                        attempts.c.run_id == run_id, attempts.c.key == key
                    )
                )
                .mappings()
                .one()
            )
            native = _native(run_id)
            if (native.status, native.completed_at) == (
                intent["native_status"],
                intent["completed_at"],
            ):
                _rewind(run_id, intent["start_step"])
            elif native.status in runs.NATIVE_TERMINAL:
                raise runs.RunConflict(
                    "The native completion no longer matches the retry intent."
                )
            # A new worker is fenced on the same row. If we lose the ACK or this commit,
            # it applies this already durable reset in begin_attempt before admitting work.
            runs.activate_retry(db, row)
    except (dbos_error.DBOSException, SQLAlchemyError, ConnectionError) as exc:
        raise RetryUnavailable(
            "Retry intent is pending. Repeat the same Idempotency-Key to reconcile it."
        ) from exc
