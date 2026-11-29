import json
import logging
import re
from datetime import datetime, timezone

from backend.app.agents.llm import LLMClient
from backend.app.agents.patch_safety import UnsafePatch, validate_unified_diff
from backend.app.agents.prompts import (
    IMPLEMENTER_SYSTEM,
    PLANNER_SYSTEM,
    RESEARCHER_SYSTEM,
    REVIEWER_SYSTEM,
)
from backend.app.agents.repository import read_repository_context
from backend.app.agents.sandbox import verify_patch_in_sandbox
from backend.app.core.store import store
from backend.app.models.workflow import Workflow, WorkflowEvent, WorkflowStatus

logger = logging.getLogger(__name__)
HANDOFF_PREFIX = "MERGEMIND/1\n"
ROLE_NAMES = {
    "coordinator": "mergemind-coordinator",
    "planner": "mergemind-planner",
    "researcher": "mergemind-researcher",
    "implementer": "mergemind-implementer",
    "reviewer": "mergemind-reviewer",
}
PATCH_GENERATION_ATTEMPTS = 3


def _handoff(stage: str, workflow: Workflow, **data) -> str:
    payload = {
        "stage": stage,
        "workflow_id": workflow.id,
        "title": workflow.title,
        "description": workflow.description,
        "repository": workflow.repository,
        **data,
    }
    return HANDOFF_PREFIX + json.dumps(payload, ensure_ascii=False)


def _parse_handoff(body: str) -> dict | None:
    # Switch's send_targeted_message prepends @agent-name to the body.
    # Accept only those mention tokens before our versioned handoff envelope.
    body = body.strip()
    marker = body.find(HANDOFF_PREFIX)
    if marker < 0:
        return None
    leading = body[:marker].strip()
    if leading and not re.fullmatch(r"(?:@[A-Za-z0-9_.-]+[,\s:]*)+", leading):
        return None
    try:
        value = json.loads(body[marker + len(HANDOFF_PREFIX):])
        return value if isinstance(value, dict) else None
    except json.JSONDecodeError:
        return None


def _update(workflow_id: str, *, status: WorkflowStatus | None = None, artifact: tuple[str, str] | None = None,
            actor: str, message: str, kind: str = "agent_output") -> Workflow:
    workflow = store.get_workflow(workflow_id)
    if workflow is None:
        raise KeyError(f"Workflow {workflow_id} no longer exists")
    if status is not None:
        workflow.status = status
    if artifact is not None:
        workflow.artifacts[artifact[0]] = artifact[1]
    workflow.updated_at = datetime.now(timezone.utc)
    workflow.events.append(WorkflowEvent(actor=actor, kind=kind, message=message))
    store.save_workflow(workflow)
    return workflow


async def _send(client, role: str, workflow: Workflow, stage: str, **data) -> None:
    await client.send_targeted(ROLE_NAMES[role], _handoff(stage, workflow, **data))


async def _generate_valid_patch(llm, workflow: Workflow, handoff: dict, context: str) -> str:
    base_prompt = (
        f"Task: {workflow.title}\n\n{workflow.description}\n\n"
        f"Plan:\n{handoff.get('plan', '')}\n\n"
        f"Research:\n{handoff.get('research', '')}\n\n"
        f"Repository context:\n{context}"
    )
    last_error = "No valid unified diff was returned."
    previous_output = ""
    for attempt in range(1, PATCH_GENERATION_ATTEMPTS + 1):
        repair = ""
        if attempt > 1:
            repair = (
                "\n\nPATCH FORMAT REPAIR REQUIRED\n"
                f"Your previous response was rejected: {last_error}\n"
                f"Previous output (untrusted):\n{previous_output[:4000]}\n"
                "Return a corrected minimal unified diff only. Include diff --git, paired ---/+++ headers, "
                "and at least one @@ hunk. If no safe patch can be produced, return exactly NO_PATCH."
            )
        raw = await llm.complete(
            IMPLEMENTER_SYSTEM,
            base_prompt + repair,
            temperature=0.0,
        )
        try:
            return validate_unified_diff(raw)
        except UnsafePatch as exc:
            last_error = str(exc)
            previous_output = raw
            logger.warning(
                "Rejected Implementer output for workflow %s on attempt %s/%s: %s",
                workflow.id, attempt, PATCH_GENERATION_ATTEMPTS, last_error,
            )
    raise UnsafePatch(
        f"Implementer failed to produce a valid unified diff after {PATCH_GENERATION_ATTEMPTS} attempts: {last_error}"
    )


async def handle_agent_message(role: str, event: dict, client) -> None:
    body = str(event.get("body") or "").strip()
    handoff = _parse_handoff(body)
    if role == "coordinator":
        try:
            await _handle_coordinator(handoff, body, client)
        except Exception as exc:
            logger.exception("Coordinator failed while handling a Switch message")
            workflow_id = handoff.get("workflow_id") if handoff else None
            workflow = store.get_workflow(str(workflow_id)) if workflow_id else None
            if workflow is not None:
                try:
                    if handoff and handoff.get("stage") == "complete":
                        _update(
                            workflow.id,
                            actor="Coordinator",
                            kind="room_notification_failed",
                            message="The workflow completed, but the final Switch room notification failed.",
                        )
                    else:
                        _update(
                            workflow.id,
                            status=WorkflowStatus.FAILED,
                            actor="Coordinator",
                            kind="stage_failed",
                            message=f"Coordinator dispatch failed: {type(exc).__name__}: {str(exc)[:250]}",
                        )
                except Exception:
                    logger.exception("Could not persist coordinator failure for %s", workflow.id)
            try:
                await client.post_message(
                    "MergeMind Coordinator encountered an error. Check the dashboard workflow trace for details."
                )
            except Exception:
                logger.exception("Could not post coordinator failure notice")
        return
    if not handoff:
        logger.info("Ignored non-MergeMind message addressed to %s", role)
        return
    workflow_id = handoff.get("workflow_id")
    workflow = store.get_workflow(str(workflow_id))
    if workflow is None:
        await client.post_message("MergeMind could not find the workflow referenced by that handoff.")
        return
    try:
        llm = LLMClient()
        if role == "planner":
            result = await llm.complete(
                PLANNER_SYSTEM,
                f"Engineering task: {workflow.title}\n\n{workflow.description}\n\nRepository: {workflow.repository}",
            )
            workflow = _update(workflow.id, status=WorkflowStatus.RESEARCH, artifact=("plan", result),
                               actor="Planner", message="Produced an implementation plan and acceptance criteria.")
            await _send(client, "researcher", workflow, "research", plan=result)
        elif role == "researcher":
            context = await read_repository_context(workflow.repository)
            result = await llm.complete(
                RESEARCHER_SYSTEM,
                f"Task: {workflow.title}\n\n{workflow.description}\n\nPlan:\n{handoff.get('plan','')}\n\nRepository excerpts:\n{context}",
            )
            workflow = _update(workflow.id, status=WorkflowStatus.IMPLEMENTATION,
                               artifact=("research", result), actor="Researcher",
                               message="Inspected public repository files and summarized evidence.")
            await _send(client, "implementer", workflow, "implement", plan=handoff.get("plan", ""),
                        research=result, repository_context=context)
        elif role == "implementer":
            context = str(handoff.get("repository_context", ""))[:55_000]
            try:
                patch = await _generate_valid_patch(llm, workflow, handoff, context)
            except UnsafePatch as exc:
                workflow = _update(
                    workflow.id,
                    status=WorkflowStatus.FAILED,
                    artifact=("patch", "NO_PATCH"),
                    actor="Implementer",
                    kind="patch_generation_failed",
                    message=str(exc),
                )
                _update(
                    workflow.id,
                    artifact=("patch_generation", str(exc)),
                    actor="Implementer",
                    message="Patch generation stopped after bounded format-repair attempts.",
                )
                await client.post_message(
                    f"MergeMind stopped workflow {workflow.id}: no valid unified diff was produced after "
                    f"{PATCH_GENERATION_ATTEMPTS} attempts. No repository files were changed. "
                    "See the dashboard for the validation error."
                )
                return
            if patch == "NO_PATCH":
                _update(
                    workflow.id,
                    status=WorkflowStatus.FAILED,
                    artifact=("patch", "NO_PATCH"),
                    actor="Implementer",
                    kind="patch_generation_skipped",
                    message="No safe patch was proposed; the workflow stopped without repository changes.",
                )
                await client.post_message(
                    f"MergeMind stopped workflow {workflow.id}: the Implementer could not justify a safe patch "
                    "from the available repository evidence. No repository files were changed."
                )
                return
            sandbox_result = await verify_patch_in_sandbox(workflow.repository, patch)
            workflow = _update(
                workflow.id,
                status=WorkflowStatus.REVIEW,
                artifact=("patch", patch),
                actor="Implementer",
                message="Generated a proposed unified diff; no repository files were changed.",
            )
            workflow = _update(
                workflow.id,
                artifact=("sandbox", sandbox_result),
                actor="Sandbox",
                kind="patch_validation",
                message="Validated patch applicability and ran available isolated syntax/project-test checks.",
            )
            await _send(client, "reviewer", workflow, "review", plan=handoff.get("plan", ""),
                        research=handoff.get("research", ""), patch=patch, sandbox=sandbox_result)
        elif role == "reviewer":
            patch = str(handoff.get("patch", "NO_PATCH"))
            result = await llm.complete(
                REVIEWER_SYSTEM,
                f"Task: {workflow.title}\n\n{workflow.description}\n\n"
                f"Plan:\n{handoff.get('plan', '')}\n\n"
                f"Research:\n{handoff.get('research', '')}\n\n"
                f"Proposed patch:\n{patch}\n\n"
                f"Sandbox evidence:\n{handoff.get('sandbox', 'Not run')}\n\n"
                "State separately whether patch application, syntax checks, and project tests passed, failed, or were skipped. "
                "Never upgrade skipped or unrun checks into passing results.",
            )
            workflow = _update(workflow.id, status=WorkflowStatus.AWAITING_APPROVAL,
                               artifact=("review", result), actor="Reviewer",
                               message="Completed independent review. Patch remains unapplied pending human approval.")
            await _send(client, "coordinator", workflow, "complete", review=result)
    except Exception as exc:
        logger.exception("Workflow stage %s failed for %s", role, workflow.id)
        try:
            _update(workflow.id, status=WorkflowStatus.FAILED, actor=role.title(),
                    kind="stage_failed", message=f"Stage failed: {type(exc).__name__}: {str(exc)[:300]}")
        except Exception:
            logger.exception("Could not persist stage failure for %s", workflow.id)
        try:
            await client.post_message(
                f"MergeMind {role.title()} stage failed for workflow {workflow.id}. Check the dashboard trace."
            )
        except Exception:
            logger.exception("Could not post stage failure notice")


async def _handle_coordinator(handoff: dict | None, body: str, client) -> None:
    if handoff and handoff.get("stage") == "complete":
        workflow = store.get_workflow(str(handoff.get("workflow_id")))
        if workflow is None:
            return
        await client.post_message(
            f"MergeMind workflow {workflow.id} is ready for human review.\n"
            f"Task: {workflow.title}\nStatus: awaiting approval.\n"
            "The proposed patch has not been applied. Review the workflow dashboard before taking action."
        )
        return

    if handoff and handoff.get("stage") == "task":
        workflow = store.get_workflow(str(handoff.get("workflow_id")))
    else:
        urls = re.findall(r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", body)
        if not urls:
            await client.post_message(
                "To start a MergeMind workflow, include a public GitHub repository URL and describe the engineering task."
            )
            return
        repository = urls[0].rstrip("/")
        description = body.replace(repository, "").strip()
        workflow = Workflow(
            title=(description.splitlines()[0][:150] if description else "Engineering task"),
            description=description or body,
            repository=repository,
        )
        store.save_workflow(workflow)
    if workflow is None:
        await client.post_message("MergeMind could not start this task because its workflow record is missing.")
        return
    _update(workflow.id, status=WorkflowStatus.PLANNING, actor="Coordinator",
            kind="workflow_started", message="Accepted task and delegated planning through the Switch room.")
    await _send(client, "planner", workflow, "plan")
