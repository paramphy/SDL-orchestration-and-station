from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session, joinedload
from app.database.session import get_db
from app.models import Experiment, Task, TaskEvent
from app.services_orchestration import (
    has_output_conflict_marker,
    is_output_conflict_task,
    output_conflict_message,
    parse_experiment_yaml,
    resolve_output_conflict,
    SHARED_ROOT,
    utcnow,
    cancel_unissued_task,
)

router = APIRouter()

class ExperimentImport(BaseModel):
    yaml_text: str

def serialize(e: Experiment, db: Session):
    tasks = db.query(Task).options(joinedload(Task.machine)).filter(Task.experiment_id == e.id).order_by(Task.id).all()
    try:
        _, planned = parse_experiment_yaml(e.source_yaml or "")
        planned_steps = [{"step_id": s["step_id"], "name": s["name"], "operation": s["operation"], "machine_id": s["machine_id"]} for s in planned]
    except Exception:
        planned_steps = []
    return {
        "id": e.id, "experiment_id": e.experiment_id, "source_experiment_id": e.source_experiment_id,
        "campaign_id": e.campaign.campaign_id if e.campaign else None,
        "campaign_order": e.campaign_order, "name": e.name, "status": e.status,
        "control_command": e.control_command, "current_step_index": e.current_step_index,
        "scheduler_error": e.scheduler_error,
        "created_at": e.created_at.isoformat() if e.created_at else None,
        "planned_steps": planned_steps,
        "tasks": [{
            "id": t.id, "task_id": t.task_id, "step_id": t.step_id, "name": t.name,
            "operation": t.operation or t.task_type, "status": t.status,
            "machine_id": t.machine.machine_id if t.machine else None,
            "machine_name": t.machine.name if t.machine else None, "instrument_id": t.instrument_id, "destination": t.destination,
            "output_files": t.output_files,
            "error": output_conflict_message(t) or t.error,
            "output_conflict": is_output_conflict_task(t),
            "created_at": t.created_at.isoformat() if t.created_at else None,
            "started_at": t.started_at.isoformat() if t.started_at else None,
            "completed_at": t.completed_at.isoformat() if t.completed_at else None
        } for t in tasks]
    }

@router.get("")
def list_experiments(offset: int = 0, limit: int = 10, db: Session = Depends(get_db)):
    query = db.query(Experiment).order_by(Experiment.id.desc())
    limit = max(1, min(limit, 100))
    offset = max(0, offset)
    items = query.offset(offset).limit(limit).all()
    return {"total": query.count(), "offset": offset, "limit": limit,
            "experiments": [serialize(e, db) for e in items]}

@router.post("/import", status_code=201)
def import_experiment(payload: ExperimentImport, db: Session = Depends(get_db)):
    try:
        doc, _ = parse_experiment_yaml(payload.yaml_text)
    except Exception as exc:
        raise HTTPException(422, str(exc))
    experiment_id = str(doc["experiment_id"])
    if db.query(Experiment).filter_by(experiment_id=experiment_id).first():
        raise HTTPException(409, f"Experiment {experiment_id} already exists.")
    exp = Experiment(
        experiment_id=experiment_id, name=str(doc.get("description") or experiment_id),
        status="ready", source_yaml=payload.yaml_text,
        data_path=str(SHARED_ROOT / "data" / experiment_id), control_command="run", current_step_index=0
    )
    db.add(exp)
    db.commit()
    db.refresh(exp)
    return serialize(exp, db)

@router.post("/{experiment_id}/start")
def start(experiment_id: str, db: Session = Depends(get_db)):
    e = db.query(Experiment).filter_by(experiment_id=experiment_id).first()
    if not e:
        raise HTTPException(404, "Experiment not found")
    if e.campaign_id is not None:
        raise HTTPException(409, "Start the parent campaign to preserve its execution order.")
    if e.status not in ("ready", "planned"):
        raise HTTPException(409, f"Cannot start experiment in state {e.status}.")
    e.status = "running"
    e.control_command = "run"
    db.commit()
    return serialize(e, db)


@router.post("/{experiment_id}/pause")
def pause(experiment_id: str, db: Session = Depends(get_db)):
    e = db.query(Experiment).filter_by(experiment_id=experiment_id).first()
    if not e:
        raise HTTPException(404, "Experiment not found")
    if e.campaign_id is not None:
        raise HTTPException(409, "Pause the parent campaign to preserve its execution order.")
    if e.status != "running":
        raise HTTPException(409, "Only a running experiment can be paused.")
    e.status = "paused"
    e.control_command = "pause"
    db.commit()
    return serialize(e, db)


@router.post("/{experiment_id}/resume")
def resume(experiment_id: str, db: Session = Depends(get_db)):
    e = db.query(Experiment).filter_by(experiment_id=experiment_id).first()
    if not e:
        raise HTTPException(404, "Experiment not found")
    if e.campaign_id is not None:
        raise HTTPException(409, "Resume the parent campaign to preserve its execution order.")
    if e.status != "paused":
        raise HTTPException(409, "Only a paused experiment can be resumed. Reopen a stopped experiment first.")
    e.status = "running"
    e.control_command = "resume"
    db.commit()
    return serialize(e, db)


def _stop_standalone_experiment(e: Experiment, db: Session):
    if e.status in ("completed", "stopped"):
        raise HTTPException(409, f"Experiment is already {e.status}.")
    latest = (
        db.query(Task)
        .filter(Task.experiment_id == e.id)
        .order_by(Task.id.desc())
        .first()
    )
    # An unresolved output-conflict placeholder was never sent to a station.
    # Cancel it to release its temporary instrument reservation.
    if is_output_conflict_task(latest):
        latest.status = "cancelled"
        latest.completed_at = utcnow()
        db.add(TaskEvent(
            task_id=latest.id,
            event_type="output_conflict_stopped",
            message="Operator stopped the experiment without replacing the existing output.",
        ))
        e.retry_step_index = max(0, e.current_step_index - 1)
    else:
        cancel_unissued_task(
            db,
            latest,
            "unissued_task_cancelled_by_experiment_stop",
            "Experiment stopped before this task was published to a station.",
        )
    e.status = "stopped"
    e.control_command = "stop"


@router.post("/{experiment_id}/stop")
def stop(experiment_id: str, db: Session = Depends(get_db)):
    e = db.query(Experiment).filter_by(experiment_id=experiment_id).first()
    if not e:
        raise HTTPException(404, "Experiment not found")
    if e.campaign_id is not None:
        raise HTTPException(409, "Stop the parent campaign to preserve its execution order.")
    _stop_standalone_experiment(e, db)
    db.commit()
    return serialize(e, db)


@router.post("/{experiment_id}/abort")
def abort(experiment_id: str, db: Session = Depends(get_db)):
    """Backward-compatible alias; abort now uses the recoverable Stop behaviour."""
    return stop(experiment_id, db)


@router.post("/{experiment_id}/reopen")
def reopen(experiment_id: str, db: Session = Depends(get_db)):
    e = db.query(Experiment).filter_by(experiment_id=experiment_id).first()
    if not e:
        raise HTTPException(404, "Experiment not found")
    if e.campaign_id is not None:
        raise HTTPException(409, "Reopen the parent campaign to preserve its execution order.")
    if e.status not in ("stopped", "aborted"):
        raise HTTPException(409, f"Only a stopped/aborted experiment can be reopened (current state: {e.status}).")
    latest = (
        db.query(Task)
        .filter(Task.experiment_id == e.id)
        .order_by(Task.id.desc())
        .first()
    )
    if latest and (
        is_output_conflict_task(latest)
        or (
            latest.status in ("failed", "blocked", "cancelled")
            and not has_output_conflict_marker(latest)
        )
    ):
        e.status = "needs_attention"
    else:
        e.status = "paused"
    e.control_command = "pause"
    db.commit()
    return serialize(e, db)


@router.post("/{experiment_id}/retry")
def retry(experiment_id: str, db: Session = Depends(get_db)):
    e = db.query(Experiment).filter_by(experiment_id=experiment_id).first()
    if not e:
        raise HTTPException(404, "Experiment not found")
    if e.campaign_id is not None:
        raise HTTPException(409, "Retry the experiment from its parent campaign.")
    if e.status != "needs_attention":
        raise HTTPException(409, "Only an experiment needing attention can be retried.")
    latest = (
        db.query(Task)
        .filter(Task.experiment_id == e.id)
        .order_by(Task.id.desc())
        .first()
    )
    scheduler_retry = bool(e.scheduler_error)
    if not scheduler_retry and (
        not latest
        or latest.status not in ("failed", "blocked", "cancelled")
        or has_output_conflict_marker(latest)
    ):
        raise HTTPException(409, "No failed task or scheduler error is available to retry.")
    if scheduler_retry:
        # No task record was created for the failed scheduling attempt.
        e.retry_step_index = e.current_step_index
    else:
        if latest.status == "blocked":
            latest.status = "cancelled"
        db.add(TaskEvent(
            task_id=latest.id,
            event_type="retry_requested",
            message="Operator requested retry; a new task ID will be issued for the same workflow step.",
        ))
        e.retry_step_index = max(0, e.current_step_index - 1)
    e.status = "running"
    e.control_command = "run"
    db.commit()
    return serialize(e, db)


class OutputConflictResolution(BaseModel):
    decision: str


@router.post("/{experiment_id}/output-conflict")
def resolve_experiment_output_conflict(
    experiment_id: str,
    payload: OutputConflictResolution,
    db: Session = Depends(get_db),
):
    e = db.query(Experiment).filter_by(experiment_id=experiment_id).first()
    if not e:
        raise HTTPException(404, "Experiment not found")
    if e.campaign_id is not None:
        raise HTTPException(409, "Resolve this output conflict from the parent campaign.")
    if e.status != "needs_attention":
        raise HTTPException(409, "Experiment is not waiting for an output-conflict decision.")
    try:
        resolve_output_conflict(db, e, payload.decision)
    except (ValueError, OSError, FileExistsError) as exc:
        db.rollback()
        raise HTTPException(409, str(exc))
    db.commit()
    return serialize(e, db)
