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
from por.brief import MAX_AI_EDITS, MAX_CLARIFICATIONS, MAX_EDITS
from por.config import Settings, database_url, positive_env
from por.report import InvalidReport


async def _tx(name, operation, *args):
    return await asyncio.to_thread(runs.transaction, name, operation, *args)


async def _wait_for_human(run_id, kind, values, seconds, prior=None):
    wait = await _tx(
        "por.open_interaction",
        runs.open_interaction,
        run_id,
        kind,
        values,
        seconds,
        prior,
    )
    command = await DBOS.recv_async(
        runs.human_topic(wait["generation"]),
        timeout_seconds=max(0, wait["expires_at"] - time()),
    )
    if command is not None:
        if command["kind"] == "cancel":
            raise runs.RunCancelled("Run cancelled while waiting for human input.")
        if command["kind"] != kind or command["version"] != wait["version"]:
            raise ValueError(
                "The journaled decision differs from the pending interaction."
            )
    return command, wait


async def _approved_brief(
    run_id: str, question: str, settings: Settings
) -> tuple[dict | None, str]:
    replies = []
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
        await _tx("por.plan_completed", runs.plan_completed, run_id, decision["action"])
        if decision["action"] == "ready":
            break
        reply, _ = await _wait_for_human(
            run_id,
            "clarification",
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
        await _tx("por.resume_planning", runs.set_phase, run_id, "planning")

    brief_md = decision["brief_md"]
    wait = None
    edits_remaining, ai_remaining = MAX_EDITS, MAX_AI_EDITS
    updated_by = ai_error = None
    while True:
        approval, wait = await _wait_for_human(
            run_id,
            "approval",
            {
                "brief_md": brief_md,
                "edits_remaining": edits_remaining,
                "ai_edits_remaining": ai_remaining,
                "updated_by": updated_by,
                "ai_error": ai_error,
            },
            limit,
            wait,
        )
        if approval is None:
            return None, "expired"
        if approval["decision"] == "reject":
            return None, "rejected"
        if approval["decision"] == "approve":
            return {
                "version": wait["version"],
                "markdown": brief_md,
                "clarifications": replies,
            }, "research"
        updated_by = ai_error = None
        if approval["decision"] == "edit":
            brief_md = approval["brief_md"]
            edits_remaining -= 1
            updated_by = "manual"
        else:
            await _tx(
                "por.revision_started",
                runs.set_phase,
                run_id,
                "revising_brief",
                "brief_revision_started",
            )
            revision = await DBOS.run_step_async(
                {"name": "por.revise_brief"},
                runtime.revise_brief,
                run_id,
                question,
                replies,
                brief_md,
                approval["feedback"],
                settings,
            )
            ai_error = revision.get("error")
            if ai_error is None:
                brief_md = revision["brief_md"]
                ai_remaining -= 1
                updated_by = "ai"


@DBOS.workflow(name=runs.WORKFLOW)
async def run_workflow(run_id: str) -> str:
    stage = "planning"
    execution = None
    try:
        # Physical receipts belong to executor attempts and deliberately are not replayed.
        generation = await asyncio.to_thread(runs.begin_attempt, run_id)
        execution = runs.execution_generation.set((run_id, generation))
        request = await _tx("por.begin", runs.begin_run, run_id)
        settings = Settings.model_validate(request["configuration"])
        question = request["question"]
        if request["request"].get("images"):
            stage = "image"
            await _tx(
                "por.image_started",
                runs.set_phase,
                run_id,
                "understanding_images",
                "image_understanding_started",
            )
            recognized = await DBOS.run_step_async(
                {"name": "por.understand_images"},
                runtime.understand_images,
                run_id,
                question,
                settings,
            )
            await _tx("por.image_ready", runs.store_image_context, run_id, recognized)
            question += (
                "\n\n用户上传图片的识别结果（用户提供材料，待独立核实）\n" + recognized
            )
        stage = "planning"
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
                runtime.VisionInputError,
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
    finally:
        if execution is not None:
            runs.execution_generation.reset(execution)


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
