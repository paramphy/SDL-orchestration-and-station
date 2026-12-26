from __future__ import annotations

import json
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session, joinedload

from app.core.config import (
    HEARTBEAT_DIRECTORY,
    HEARTBEAT_STALE_SECONDS,
    INSTRUCTION_DIRECTORY,
    SHARED_ROOT,
)
from app.database.session import get_db
from app.models import Instrument, Task, TaskEvent
from app.services_orchestration import _heartbeat_is_fresh, _parse_dt, utcnow

router = APIRouter()


class MarkTaskFailedRequest(BaseModel):
    instrument_checked: bool
    note: str = Field(min_length=3, max_length=1000)


@router.get('')
def list_tasks(db: Session = Depends(get_db)):
    rows = (
        db.query(Task)
        .options(joinedload(Task.machine), joinedload(Task.experiment))
        .order_by(Task.id.desc())
        .all()
    )
    return [
        {
            'id': t.id,
            'task_id': t.task_id,
            'experiment_id': t.experiment.experiment_id if t.experiment else None,
            'step_id': t.step_id,
            'name': t.name,
            'operation': t.operation or t.task_type,
            'status': t.status,
            'machine_id': t.machine.machine_id if t.machine else None,
            'machine_name': t.machine.name if t.machine else None,
            'instrument_id': t.instrument_id,
            'destination': t.destination,
            'output_files': t.output_files,
            'error': t.error,
            'created_at': t.created_at.isoformat() if t.created_at else None,
            'started_at': t.started_at.isoformat() if t.started_at else None,
            'completed_at': t.completed_at.isoformat() if t.completed_at else None,
        }
        for t in rows
    ]


def _heartbeat_payload(instrument_id: str) -> dict | None:
    path = (
        Path(SHARED_ROOT)
        / HEARTBEAT_DIRECTORY
        / "instruments"
        / f"{instrument_id}.json"
    )
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def _quarantine_unclaimed_instruction(task: Task) -> Path | None:
    """Move a leftover unclaimed instruction out of the station's task-*.json glob."""
    if not task.machine:
        return None
    instruction = (
        Path(SHARED_ROOT)
        / INSTRUCTION_DIRECTORY
        / task.machine.machine_id
        / f"{task.task_id}.json"
    )
    if not instruction.exists():
        return None
    quarantined = instruction.with_name(instruction.name + ".cancelled")
    if quarantined.exists():
        quarantined = instruction.with_name(
            instruction.name + f".cancelled-{uuid.uuid4().hex[:8]}"
        )
    instruction.replace(quarantined)
    return quarantined


def _restore_quarantined_instruction(quarantined: Path | None, task: Task) -> None:
    if quarantined is None or not quarantined.exists() or not task.machine:
        return
    instruction = (
        Path(SHARED_ROOT)
        / INSTRUCTION_DIRECTORY
        / task.machine.machine_id
        / f"{task.task_id}.json"
    )
    if not instruction.exists():
        quarantined.replace(instruction)


@router.post('/{task_id}/mark-failed')
def mark_task_failed(
    task_id: str,
    payload: MarkTaskFailedRequest,
    db: Session = Depends(get_db),
):
    """Fail a stranded task only after physical inspection and station-identity checks."""
    if not payload.instrument_checked:
        raise HTTPException(
            400,
            "Confirm that the instrument was inspected and is no longer executing.",
        )

    task = db.query(Task).filter_by(task_id=task_id).first()
    if task is None:
        raise HTTPException(404, "Task not found.")
    recoverable_statuses = ("pending", "waiting_for_operator", "running")
    if task.status not in recoverable_statuses:
        raise HTTPException(
            409,
            "Only pending, waiting_for_operator, or running tasks can be manually failed "
            f"(current status: {task.status}).",
        )
    if isinstance(task.error, str) and task.error.startswith("OUTPUT_CONFLICT:"):
        raise HTTPException(
            409,
            "This is an output-directory decision, not a stranded station task. Resolve the output conflict instead.",
        )
    if not task.instrument_id:
        raise HTTPException(
            409,
            "The task has no instrument identity; inspect and resolve it manually.",
        )

    instrument = (
        db.query(Instrument)
        .filter_by(instrument_id=task.instrument_id)
        .first()
    )
    if instrument is None:
        raise HTTPException(409, "The task's instrument is not registered.")

    heartbeat = _heartbeat_payload(task.instrument_id)
    heartbeat_time = _parse_dt(
        (heartbeat or {}).get("updated_at")
        or (heartbeat or {}).get("timestamp")
        or (heartbeat or {}).get("last_seen")
    ) or _parse_dt(instrument.last_heartbeat)
    heartbeat_fresh = bool(
        heartbeat_time
        and _heartbeat_is_fresh(heartbeat_time, utcnow(), HEARTBEAT_STALE_SECONDS)
    )
    if heartbeat_fresh:
        if heartbeat is None or "current_task_id" not in heartbeat:
            raise HTTPException(
                409,
                "The station heartbeat is fresh but does not report current_task_id. "
                "Update the station agent before using automatic recovery.",
            )
        if heartbeat.get("current_task_id") == task.task_id:
            raise HTTPException(
                409,
                "The station still reports this task as active. Do not release its reservation.",
            )

    # A pending instruction must be made unclaimable before the reservation is
    # released. If the station wins the rename race, re-read its heartbeat before
    # deciding whether this task can safely be failed.
    quarantined = None
    try:
        quarantined = _quarantine_unclaimed_instruction(task)
    except FileNotFoundError:
        heartbeat = _heartbeat_payload(task.instrument_id)
        if heartbeat and heartbeat.get("current_task_id") == task.task_id:
            raise HTTPException(
                409,
                "The station claimed this task while recovery was being requested.",
            )
    except OSError as exc:
        raise HTTPException(
            503,
            f"Could not safely quarantine the unclaimed instruction: {exc}",
        )

    # Close the claim race: a station publishes current_task_id before its
    # atomic instruction rename. Re-read after quarantining the inbox file so
    # a claim that began just after the first heartbeat read cannot be missed.
    latest_heartbeat = _heartbeat_payload(task.instrument_id)
    latest_heartbeat_time = _parse_dt(
        (latest_heartbeat or {}).get("updated_at")
        or (latest_heartbeat or {}).get("timestamp")
        or (latest_heartbeat or {}).get("last_seen")
    )
    if latest_heartbeat_time and _heartbeat_is_fresh(
        latest_heartbeat_time, utcnow(), HEARTBEAT_STALE_SECONDS
    ):
        if latest_heartbeat is None or "current_task_id" not in latest_heartbeat:
            _restore_quarantined_instruction(quarantined, task)
            raise HTTPException(
                409,
                "The station heartbeat no longer exposes task identity. Update the station agent before recovery.",
            )
        if latest_heartbeat.get("current_task_id") == task.task_id:
            _restore_quarantined_instruction(quarantined, task)
            raise HTTPException(
                409,
                "The station claimed or is still handling this task. Do not release its reservation.",
            )

    error_message = (
        f"Manually marked failed after instrument inspection: {payload.note.strip()}"
    )
    try:
        updated = (
            db.query(Task)
            .filter(
                Task.id == task.id,
                Task.status.in_(recoverable_statuses),
            )
            .update(
                {
                    "status": "failed",
                    "completed_at": utcnow(),
                    "error": error_message,
                },
                synchronize_session=False,
            )
        )
        if updated != 1:
            db.rollback()
            _restore_quarantined_instruction(quarantined, task)
            raise HTTPException(
                409,
                "Task status changed during recovery. Refresh the queue and inspect the station again.",
            )

        task.status = "failed"
        task.completed_at = utcnow()
        task.error = error_message
        db.add(
            TaskEvent(
                task_id=task.id,
                event_type="manually_marked_failed",
                message=task.error,
            )
        )
        db.commit()
    except HTTPException:
        raise
    except Exception:
        db.rollback()
        _restore_quarantined_instruction(quarantined, task)
        raise

    return {
        "task_id": task.task_id,
        "status": task.status,
        "error": task.error,
        "message": "Task marked failed. Its instrument reservation is now released.",
    }
