"""The single durable research Workflow and its DBOS executor entry point."""

import asyncio
import threading
from time import time

from agents.exceptions import UserError
from dbos import DBOS
from dbos import error as dbos_error
from openai import APIStatusError

from por import runs, runtime
from por.agents import SpecialistExecutionError
from por.brief import MAX_CLARIFICATIONS, MAX_EDITS
from por.config import Settings, database_url, positive_env
from por.report import InvalidReport


async def _tx(name, operation, *args):
    return await asyncio.to_thread(runs.transaction, name, operation, *args)


async def _wait_for_human(run_id, kind, version, values, seconds, deadline=None):
    deadline = await _tx(
        "por.open_interaction",
        runs.open_interaction,
        run_id,
        kind,
        version,
        values,
        seconds,
        deadline,
    )
    command = await DBOS.recv_async(
        runs.HUMAN_TOPIC, timeout_seconds=max(0, deadline - time())
    )
    if command is not None:
        if command["kind"] == "cancel":
            raise runs.RunCancelled("Run cancelled while waiting for human input.")
        if command["kind"] != kind or command["version"] != version:
            raise ValueError(
                "The journaled decision differs from the pending interaction."
            )
    return command, deadline


async def _approved_brief(
    run_id: str, question: str, settings: Settings
) -> tuple[dict | None, str]:
    replies = []
    version = 1
    limit = settings.interaction_timeout_seconds

    while True:
        may_ask = len(replies) < MAX_CLARIFICATIONS and not any(
            reply["skip"] for reply in replies
        )
        decision = await DBOS.run_step_async(
            {"name": "por.plan"},
            runtime.plan,
            run_id,
            question,
            settings,
            replies,
            may_ask,
        )
        if decision["action"] == "ready":
            break
        reply, _ = await _wait_for_human(
            run_id,
            "clarification",
            version,
            {"questions": decision["questions"]},
            limit,
        )
        if reply is None:
            return None, "expired"
        replies.append(
            {
                "questions": decision["questions"],
                "answers": reply["answers"],
                "skip": reply["skip"],
            }
        )
        version += 1
        await _tx("por.resume_planning", runs.set_phase, run_id, "planning")

    brief_md = decision["brief_md"]
    deadline = None
    for edits_remaining in range(MAX_EDITS, -1, -1):
        approval, deadline = await _wait_for_human(
            run_id,
            "approval",
            version,
            {"brief_md": brief_md, "edits_remaining": edits_remaining},
            limit,
            deadline,
        )
        if approval is None:
            return None, "expired"
        if approval["decision"] == "reject":
            return None, "rejected"
        if approval["decision"] == "approve":
            return {
                "version": version,
                "markdown": brief_md,
                "clarifications": replies,
            }, "research"
        brief_md = approval["brief_md"]
        version += 1
    raise ValueError("The approval journal exceeded the edit limit.")


@DBOS.workflow(name=runs.WORKFLOW)
async def run_workflow(run_id: str) -> str:
    stage = "planning"
    try:
        # Physical receipts belong to executor attempts and deliberately are not replayed.
        await asyncio.to_thread(runs.begin_attempt, run_id)
        request = await _tx("por.begin", runs.begin_run, run_id)
        settings = Settings.model_validate(request["configuration"])
        question = request["question"]
        brief, outcome = await _approved_brief(run_id, question, settings)
        if brief is None:
            return await _tx("por.finish", runs.finish, run_id, outcome)

        stage = "research"
        await _tx("por.lock_brief", runs.store_brief, run_id, brief)
        research = await runtime.research(
            run_id,
            request["request"]["case_id"],
            request["case_version"],
            question,
            brief,
            settings,
        )
        await _tx("por.research_result", runs.store_research, run_id, research)

        stage = "report"
        report = await DBOS.run_step_async(
            {"name": "por.generate_report"},
            runtime.report,
            run_id,
            question,
            brief,
            research,
            settings,
        )
        return await _tx("por.finish", runs.finish, run_id, "completed", report)
    except runs.RunCancelled:
        return await _tx("por.finish", runs.finish, run_id, "cancelled")
    except (
        dbos_error.DBOSWorkflowCancelledError,
        dbos_error.DBOSWorkflowConflictIDError,
    ):
        raise
    except Exception as exc:
        error = (
            exc.__cause__
            if isinstance(exc, UserError) and isinstance(exc.__cause__, APIStatusError)
            else exc
        )
        failure = {"stage": stage, "kind": type(error).__name__}
        if isinstance(error, APIStatusError):
            failure["provider_status"] = error.status_code
        if isinstance(
            error,
            (
                InvalidReport,
                SpecialistExecutionError,
                runs.CallLimitReached,
                runs.TokenLimitReached,
            ),
        ):
            failure["detail"] = str(error)
        outcome = await _tx("por.finish", runs.finish, run_id, "failed", None, failure)
        if outcome == "failed":
            raise RuntimeError(
                f"Research failed in {stage} ({failure['kind']})."
            ) from None
        return outcome


def launch_worker(executor_id: str) -> None:
    DBOS(
        config={
            "name": runs.APP,
            "system_database_url": database_url(),
            "dbos_system_schema": runs.SYSTEM,
            "application_version": runs.VERSION,
            "executor_id": executor_id,
            "log_level": "WARNING",
            "db_engine_kwargs": {"connect_args": {"connect_timeout": 5}},
        }
    )
    runs.prepare_database()
    DBOS.listen_queues([runs.QUEUE])
    DBOS.launch()
    DBOS.register_queue(
        runs.QUEUE,
        worker_concurrency=positive_env("POR_WORKER_CONCURRENCY", 4),
        polling_interval_sec=0.25,
    )


def run_worker(executor_id: str) -> None:
    try:
        launch_worker(executor_id)
        print(f"DBOS worker ready ({executor_id}).", flush=True)
        threading.Event().wait()
    except KeyboardInterrupt:
        pass
    finally:
        DBOS.destroy(workflow_completion_timeout_sec=5)
