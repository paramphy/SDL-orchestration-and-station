from __future__ import annotations
import json, uuid, os, logging, re
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any
import yaml
from sqlalchemy.orm import Session
from app.core.config import (APP_CONFIG, SHARED_ROOT, HEARTBEAT_STALE_SECONDS, HEARTBEAT_FUTURE_TOLERANCE_SECONDS, MONITOR_INTERVAL_SECONDS, INSTRUCTION_DIRECTORY, STATUS_DIRECTORY, HEARTBEAT_DIRECTORY, EXPERIMENTS_DIRECTORY, OUTPUT_DIRECTORY)
from app.database.session import SessionLocal
from app.models import Campaign, Experiment, Task, TaskEvent, Machine, Instrument


def utcnow(): return datetime.now(timezone.utc)
def iso(dt): return dt.isoformat() if dt else None

def load_config():
    # Loaded once at application startup from orchestration_config.yaml.
    return APP_CONFIG

def _routes():
    cfg=load_config(); return cfg.get('routes', {})

def _station_dirs():
    cfg=load_config(); return cfg.get('stations', {})

def _normal(s: str) -> str:
    return ''.join(c.lower() if c.isalnum() else '_' for c in s).strip('_')


def _resolve_step_instrument(step: dict[str, Any]) -> str | None:
    """Resolve an instrument from its canonical technique, never its occurrence suffix."""
    machine_id = str(step.get("machine_id") or "")
    station = _station_dirs().get(machine_id, {})
    configured = station.get("instruments", []) if isinstance(station, dict) else []
    configured_ids = list(configured.keys()) if isinstance(configured, dict) else list(configured)
    configured_ids = [str(value) for value in configured_ids if str(value).strip()]

    explicit = str(step.get("instrument_id") or "").strip()
    if explicit:
        return next((value for value in configured_ids if _normal(value) == _normal(explicit)), None)

    # Repeated techniques have suffixes such as _02. Strip only the generated
    # occurrence suffix before resolving the technique-to-instrument mapping.
    base_step_id = re.sub(r"_\d+$", "", str(step.get("step_id") or ""))
    technique_key = _normal(base_step_id)
    aliases = {technique_key}
    operation_key = _normal(str(step.get("operation") or ""))
    if operation_key:
        aliases.add(operation_key)
    if technique_key in {"thorlabs_camera", "thorcam"} or operation_key == "camera_capture":
        aliases.update({"thorlabs_camera", "thorcam"})

    matches = [
        value for value in configured_ids
        if _normal(value) in aliases
    ]
    # Fail closed on ambiguous or unmapped techniques. Do not silently route an
    # unrelated operation to the only instrument registered on a station.
    return matches[0] if len(matches) == 1 else None


ACTIVE_TASK_STATUSES = ('waiting_for_station', 'dispatch_pending', 'dispatching', 'pending', 'waiting_for_operator', 'running', 'blocked')


def _station_is_ready(db: Session, machine_id: str, instrument_id: str | None) -> bool:
    """Require fresh machine and instrument heartbeats before issuing a task."""
    if not instrument_id:
        return False
    machine = db.query(Machine).filter_by(machine_id=machine_id).first()
    instrument = db.query(Instrument).filter_by(instrument_id=instrument_id).first()
    return bool(
        machine
        and machine.is_online is True
        and instrument
        and instrument.machine_id == machine.id
        and instrument.is_alive is True
        and instrument.status not in {"offline", "unavailable", "error", "fault", "unknown"}
    )


def _instrument_is_available(db: Session, instrument_id: str | None, machine_id: int) -> bool:
    """Return whether a physical instrument can accept another task.

    A task reserves its instrument from the moment it is queued for a station,
    including while the station is offline, awaiting an operator, running, or
    blocked. Terminal tasks release the reservation.

    Older task records may not contain instrument_id. Such a task conservatively
    reserves every instrument on its machine until its status becomes terminal.
    An unresolved instrument assignment is treated the same way: it may run only
    when the target machine has no other active task.
    """
    requested_id = _normal(str(instrument_id)) if instrument_id else None
    active_tasks = db.query(Task).filter(Task.status.in_(ACTIVE_TASK_STATUSES)).all()

    for active in active_tasks:
        active_id = _normal(str(active.instrument_id)) if active.instrument_id else None
        if requested_id and active_id and active_id == requested_id:
            return False
        # A legacy task with no instrument identity reserves its whole machine.
        # If even its machine is unknown, fail closed and treat it as global.
        if active_id is None and (active.machine_id is None or active.machine_id == machine_id):
            return False
        # If the requested instrument cannot be resolved, reserve the target
        # machine rather than allowing an unsafe concurrent operation.
        if requested_id is None and active.machine_id == machine_id:
            return False

    return True

def build_steps(doc: dict[str, Any]) -> list[dict[str, Any]]:
    cfg=load_config(); routes=cfg.get('routes', {}); operation_names=cfg.get('operations', {}); steps=[]; materials=doc.get('materials', {})
    synthesis=doc.get('synthesis', {})
    dep=synthesis.get('deposition') or {}
    if dep.get('enabled'):
        method = str(dep.get('method') or 'sputtering').strip()
        method_key = _normal(method)
        machine = routes.get(method_key)
        operation = operation_names.get(method_key)
        if not machine or not operation:
            raise ValueError(
                f"Deposition method '{method}' is not fully configured. Add both "
                f"routes.{method_key} and operations.{method_key} to orchestration_config.yaml."
            )
        params = {'materials': materials, 'deposition': dep}
        steps.append({
            'step_id': 'DEPOSITION',
            'name': f"Deposition ({method})",
            'machine_id': machine,
            'operation': operation,
            'parameters': params,
        })
    post = synthesis.get('post_processing') or {}
    if post.get('enabled'):
        method = str(post.get('method') or '').strip()
        method_key = _normal(method)
        machine = routes.get(method_key)
        operation = operation_names.get(method_key)
        if not method or not machine or not operation:
            raise ValueError(
                f"Post-processing method '{method or '(empty)'}' is not fully configured. "
                f"Add both routes.{method_key or '<method>'} and "
                f"operations.{method_key or '<method>'} to orchestration_config.yaml."
            )
        steps.append({
            'step_id': 'POST_PROCESSING',
            'name': f"Post-processing ({method})",
            'machine_id': machine,
            'operation': operation,
            'parameters': {'materials': materials, 'post_processing': post},
        })
    technique_occurrences: dict[str, int] = {}
    for item in doc.get('characterization') or []:
        if not item or not item.get('enabled', True): continue
        technique=str(item.get('technique') or '').strip()
        if not technique: continue
        key=_normal(technique)
        technique_occurrences[key] = technique_occurrences.get(key, 0) + 1
        occurrence = technique_occurrences[key]
        route_key = 'thorcam' if key == 'thorlabs_camera' else key
        demo_machine_override = (
            item.get('machine_id')
            if key.startswith('demo_') and cfg.get('settings', {}).get('demo_mode_enabled', False)
            else None
        )
        machine=demo_machine_override or routes.get(route_key) or routes.get(key)
        if not machine:
            raise ValueError(f"No station route configured for characterization technique '{technique}'. Add it to routes in orchestration_config.yaml.")
        params={k:v for k,v in item.items() if k not in ('technique','enabled', 'machine_id', 'experiment_name', 'experiment_type', 'sample_id', 'operator_instructions', 'instrument_id')}
        if key in ('thorcam', 'thorlabs_camera'):
            # ThorCam captures RGB images; its station consumes exposure_ms and gain.
            params.setdefault('exposure_ms', 500.0)
            params.setdefault('gain', 0)
        else:
            params.update({'materials':materials})
            if doc.get('measurement_coordinates') is not None: params['measurement_coordinates']=doc.get('measurement_coordinates')
        # Keep the instrument/technique type separate from a measurement mode
        # or user-facing experiment name. This controls the shared data folder suffix.
        base_experiment_type = str(
            item.get('experiment_type') or
            ('rgb' if key in ('thorcam', 'thorlabs_camera') else technique.lower())
        )
        # Repeated techniques need distinct output folders as well as distinct
        # task step IDs. Keep the first occurrence backward compatible.
        experiment_type = (
            base_experiment_type if occurrence == 1
            else f"{base_experiment_type}_{occurrence:02d}"
        )
        experiment_name = (
            item.get('experiment_name') or item.get('name') or
            doc.get('experiment_name') or experiment_type
        )
        step_id = key.upper() if occurrence == 1 else f"{key.upper()}_{occurrence:02d}"
        step_name = f"{technique.replace('_',' ').title()} characterization"
        if occurrence > 1:
            step_name += f" ({occurrence})"
        steps.append({
            'step_id':step_id,
            'name':step_name,
            'machine_id':machine,
            'instrument_id':item.get('instrument_id'),
            'experiment_type':experiment_type,
            'experiment_name':str(experiment_name),
            'sample_id':item.get('sample_id') or doc.get('sample_id'),
            'operator_instructions':item.get('operator_instructions') or doc.get('operator_instructions'),
            'operation':operation_names.get(key, operation_names.get(route_key, 'camera.capture' if key == 'thorlabs_camera' else key)),
            'parameters':params,
        })
    return steps

def parse_experiment_yaml(text: str):
    doc=yaml.safe_load(text)
    if not isinstance(doc, dict): raise ValueError('Experiment YAML must contain a mapping at its root.')
    experiment_id=str(doc.get('experiment_id') or '').strip()
    if not experiment_id:
        raise ValueError('experiment_id is required in the YAML.')
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,139}", experiment_id):
        raise ValueError(
            "experiment_id must start with a letter or digit and contain only "
            "letters, digits, hyphens, or underscores (maximum 140 characters)."
        )
    steps=build_steps(doc)
    if not steps: raise ValueError('The experiment contains no enabled deposition, post-processing or characterization steps.')
    return doc, steps

def _atomic_json(path: Path, payload: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp=path.with_suffix(path.suffix+'.tmp')
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding='utf-8')
    os.replace(tmp, path)


def _atomic_yaml(path: Path, payload: dict):
    """Atomically publish an experiment progress snapshot as YAML."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(
        yaml.safe_dump(payload, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    os.replace(tmp, path)

def _event(db, task, event_type, message=None):
    db.add(TaskEvent(task_id=task.id, event_type=event_type, message=message))


OUTPUT_CONFLICT_PREFIX = "OUTPUT_CONFLICT:"


def has_output_conflict_marker(task: Task | None) -> bool:
    return bool(
        task
        and isinstance(task.error, str)
        and task.error.startswith(OUTPUT_CONFLICT_PREFIX)
    )


def is_output_conflict_task(task: Task | None) -> bool:
    return bool(task and task.status == "waiting_for_operator" and has_output_conflict_marker(task))


def output_conflict_message(task: Task | None) -> str | None:
    if not has_output_conflict_marker(task):
        return None
    return str(task.error)[len(OUTPUT_CONFLICT_PREFIX):].strip()


def _experiment_data_root(exp: Experiment) -> Path:
    """Resolve the experiment's configured output root inside shared storage."""
    configured = Path(exp.data_path) if exp.data_path else Path(OUTPUT_DIRECTORY) / exp.experiment_id
    if not configured.is_absolute():
        configured = SHARED_ROOT / configured
    root = Path(SHARED_ROOT).resolve()
    resolved = configured.resolve()
    if resolved == root or root not in resolved.parents:
        raise ValueError(f"Experiment data_path escapes shared_root: {configured}")
    return resolved


def _task_output_destination(exp: Experiment, experiment_type: str) -> str:
    """Build the legacy station output layout under this run's selected data root.

    A re-import may deliberately reuse a previous experiment's data root while
    retaining a new runtime experiment ID. The destination is therefore based
    on data_path, not on the new runtime ID.
    """
    data_root = _experiment_data_root(exp)
    relative_root = data_root.relative_to(Path(SHARED_ROOT).resolve())
    return (relative_root / f"{data_root.name}_{experiment_type}").as_posix()



_PROGRESS_FILE_NAME = "experiment_progress.yaml"


def write_experiment_progress(db: Session, exp: Experiment) -> Path:
    """Write the complete experiment definition plus compact boolean progress flags.

    The source experiment definition remains at the document root. The only
    generated addition is a small progress mapping containing started,
    stopped and done flags for the experiment and its workflow steps.
    """
    data_root = _experiment_data_root(exp)
    progress_path = data_root / _PROGRESS_FILE_NAME

    source_doc, planned_steps = parse_experiment_yaml(exp.source_yaml or "")
    document = dict(source_doc)

    # areal_density is no longer part of the experiment schema. Do not carry
    # this legacy field forward from older campaign files.
    materials = document.get("materials")
    if isinstance(materials, dict):
        materials.pop("areal_density", None)

    tasks = (
        db.query(Task)
        .filter(Task.experiment_id == exp.id)
        .order_by(Task.id.asc())
        .all()
    )
    tasks_by_step: dict[str, list[Task]] = {}
    for task in tasks:
        tasks_by_step.setdefault(str(task.step_id or ""), []).append(task)

    experiment_stopped = exp.status in {"stopped", "aborted"}
    experiment_done = exp.status == "completed"
    experiment_started = bool(tasks) or exp.status in {
        "running",
        "paused",
        "needs_attention",
        "completed",
    }

    step_records = []
    for step in planned_steps:
        step_id = str(step["step_id"])
        attempts = tasks_by_step.get(step_id, [])
        latest = attempts[-1] if attempts else None
        step_done = bool(latest and latest.status == "completed")

        step_records.append({
            "step_id": step_id,
            "name": step.get("name"),
            "started": any(
                task.started_at is not None
                or task.status in {"running", "completed", "failed"}
                for task in attempts
            ),
            "stopped": bool(experiment_stopped and not step_done),
            "done": step_done,
        })

    progress = {
        "started": experiment_started,
        "stopped": experiment_stopped,
        "done": experiment_done,
        "steps": step_records,
    }
    document["progress"] = progress

    # Do not repeatedly rewrite the shared file when nothing has changed.
    if progress_path.is_file():
        try:
            previous_document = yaml.safe_load(
                progress_path.read_text(encoding="utf-8")
            )
            if previous_document == document:
                return progress_path
        except (OSError, yaml.YAMLError):
            pass

    _atomic_yaml(progress_path, document)
    return progress_path


def _update_all_experiment_progress(db: Session) -> None:
    """Refresh progress snapshots without allowing a file-write issue to stop scheduling."""
    for exp in db.query(Experiment).all():
        try:
            write_experiment_progress(db, exp)
        except Exception:
            logging.exception(
                "Could not update experiment_progress.yaml for experiment %s",
                exp.experiment_id,
            )


def _destination_path(destination: str) -> Path:
    """Resolve a relative station output destination inside the shared root."""
    relative = Path(destination)
    if relative.is_absolute() or any(part in {"", ".", ".."} for part in relative.parts):
        raise ValueError(f"Unsafe task output destination: {destination!r}")
    root = Path(SHARED_ROOT).resolve()
    resolved = (root / relative).resolve()
    if resolved == root or root not in resolved.parents:
        raise ValueError(f"Task output destination escapes shared_root: {destination!r}")
    return resolved


def _instruction_payload(exp: Experiment, task: Task) -> dict:
    doc, steps = parse_experiment_yaml(exp.source_yaml or "")
    step = next((item for item in steps if item["step_id"] == task.step_id), None)
    if step is None:
        raise ValueError(f"Could not find workflow step {task.step_id!r} for task {task.task_id}.")

    experiment_type = str(
        step.get("experiment_type")
        or ("rgb" if str(task.operation or "").lower() == "camera.capture" else task.step_id.lower())
    )
    parameters = dict(task.parameters or {})
    if str(task.operation or "").lower() != "camera.capture":
        parameters.setdefault("output_path", task.destination)
    machine_id = task.machine.machine_id if task.machine else step["machine_id"]
    return {
        "protocol_version": "1.0",
        "task_id": task.task_id,
        "machine_id": machine_id,
        "instrument_id": task.instrument_id,
        "experiment_name": str(step.get("experiment_name") or experiment_type),
        "experiment_type": experiment_type,
        "source_experiment_id": exp.source_experiment_id or exp.experiment_id,
        "campaign_id": (exp.campaign.source_campaign_id or exp.campaign.campaign_id) if exp.campaign else None,
        "campaign_run_id": exp.campaign.campaign_id if exp.campaign else None,
        "experiment_id": exp.experiment_id,
        "sample_id": step.get("sample_id") or doc.get("sample_id"),
        "step_id": task.step_id,
        "operation": task.operation or task.task_type,
        "operator_instructions": (
            step.get("operator_instructions")
            or doc.get("operator_instructions")
            or f"Prepare the sample for {step['name']}, check the instrument, then press Ready / Start."
        ),
        "parameters": parameters,
        "destination": task.destination,
        "created_at": utcnow().isoformat(),
    }


def _publish_task_instruction(db: Session, exp: Experiment, task: Task) -> None:
    """Publish one already-committed task instruction using its stable task ID."""
    instruction_path = _instruction_file(task)
    if not instruction_path.exists():
        _atomic_json(instruction_path, _instruction_payload(exp, task))
    _event(
        db,
        task,
        "issued",
        "Task instruction published; awaiting station execution/sample confirmation.",
    )


def _dispatch_pending_instructions() -> None:
    """Recoverably publish committed dispatch intents after the scheduler transaction.

    A crash after writing the file is safe: the next cycle finds the same task's
    instruction, claimed file, or status file and never creates a second task ID.
    """
    db = SessionLocal()
    try:
        pending_tasks = (
            db.query(Task)
            .filter(Task.status.in_(("dispatch_pending", "dispatching")))
            .order_by(Task.id.asc())
            .all()
        )
        for task in pending_tasks:
            try:
                # Claim dispatch with a compare-and-set transaction. Stop can
                # cancel dispatch_pending, or this claim can win; it cannot
                # race the file publication while both believe they own it.
                if task.status == "dispatch_pending":
                    claimed = (
                        db.query(Task)
                        .filter_by(id=task.id, status="dispatch_pending")
                        .update({"status": "dispatching"}, synchronize_session=False)
                    )
                    db.commit()
                    if claimed != 1:
                        continue
                    task = db.query(Task).filter_by(id=task.id).one()

                exp = db.query(Experiment).filter_by(id=task.experiment_id).first()
                if exp is None:
                    task.status = "failed"
                    task.completed_at = utcnow()
                    task.error = "Cannot dispatch task: owning experiment no longer exists."
                    _event(db, task, "dispatch_failed", task.error)
                    db.commit()
                    continue

                instruction_path = _instruction_file(task)
                claimed_path = instruction_path.with_name(instruction_path.name + ".claimed")
                status_path = _status_file(task)

                def quarantine_duplicate_instruction() -> None:
                    # A claimed record proves the station already took ownership.
                    # A leftover unclaimed copy must not remain in task-*.json,
                    # otherwise the station could execute the same task twice.
                    if instruction_path.exists():
                        duplicate_path = instruction_path.with_name(
                            instruction_path.name + ".duplicate"
                        )
                        if duplicate_path.exists():
                            duplicate_path = instruction_path.with_name(
                                instruction_path.name + f".duplicate-{uuid.uuid4().hex[:8]}"
                            )
                        os.replace(instruction_path, duplicate_path)
                        logging.warning(
                            "Quarantined duplicate instruction for task %s at %s",
                            task.task_id,
                            duplicate_path,
                        )

                # Inspect the unclaimed instruction before the claimed record.
                # If both exist, the claimed record wins and the unclaimed copy
                # is quarantined so a station glob cannot launch a second attempt.
                if status_path.exists():
                    quarantine_duplicate_instruction()
                    _sync_task_status(db, task)
                    if task.status in {"dispatch_pending", "dispatching"}:
                        task.status = "pending"
                    _event(
                        db,
                        task,
                        "dispatch_reconciled",
                        "A station status file already exists; any duplicate unclaimed instruction was quarantined.",
                    )
                elif instruction_path.exists():
                    if claimed_path.exists():
                        quarantine_duplicate_instruction()
                        task.status = "pending"
                        _event(
                            db,
                            task,
                            "dispatch_reconciled",
                            "Both instruction and claimed files existed; the unclaimed duplicate was quarantined.",
                        )
                    else:
                        task.status = "pending"
                        _event(
                            db,
                            task,
                            "dispatch_reconciled",
                            "The existing instruction file was retained; it was not overwritten.",
                        )
                elif claimed_path.exists():
                    task.status = "pending"
                    _event(
                        db,
                        task,
                        "dispatch_reconciled",
                        "A station claimed file already exists; instruction was not republished.",
                    )
                else:
                    _publish_task_instruction(db, exp, task)
                    task.status = "pending"

                db.commit()
            except Exception:
                db.rollback()
                logging.exception(
                    "Could not publish/reconcile dispatch for task %s; it will be retried with the same ID",
                    task.task_id,
                )
    finally:
        db.close()


def cancel_unissued_task(db: Session, task: Task | None, event_type: str, message: str) -> bool:
    """Cancel an unsent task with a database compare-and-set against the dispatcher."""
    if task is None or task.status not in {"waiting_for_station", "dispatch_pending"}:
        return False
    instruction_path = _instruction_file(task)
    claimed_path = instruction_path.with_name(instruction_path.name + ".claimed")
    status_path = _status_file(task)
    if instruction_path.exists() or claimed_path.exists() or status_path.exists():
        return False

    completed_at = utcnow()
    updated = (
        db.query(Task)
        .filter(
            Task.id == task.id,
            Task.status.in_(("waiting_for_station", "dispatch_pending")),
        )
        .update(
            {"status": "cancelled", "completed_at": completed_at},
            synchronize_session=False,
        )
    )
    if updated != 1:
        # The dispatcher may have won the dispatch_pending -> dispatching
        # claim after the file check. Never overwrite that state with cancelled.
        db.refresh(task)
        return False

    task.status = "cancelled"
    task.completed_at = completed_at
    _event(db, task, event_type, message)
    return True


def resolve_output_conflict(db: Session, exp: Experiment, decision: str) -> Task:
    """Resolve an output collision without silently overwriting previous data.

    Replace moves the existing output directory to a sibling backup folder before
    publishing the already-reserved task. Stop cancels the unissued task and
    leaves the experiment stopped and recoverable.
    """
    if decision not in {"replace", "stop"}:
        raise ValueError("Decision must be 'replace' or 'stop'.")

    task = (
        db.query(Task)
        .filter(Task.experiment_id == exp.id)
        .order_by(Task.id.desc())
        .first()
    )
    if not is_output_conflict_task(task):
        raise ValueError("This experiment has no unresolved output-directory conflict.")

    destination = _destination_path(task.destination or "")
    if decision == "stop":
        task.status = "cancelled"
        task.completed_at = utcnow()
        exp.retry_step_index = max(0, exp.current_step_index - 1)
        exp.status = "stopped"
        exp.control_command = "stop"
        _event(
            db,
            task,
            "output_conflict_stopped",
            f"Operator stopped the experiment because output already existed: {destination}",
        )
        return task

    backup_path = None
    if destination.exists():
        backup_path = destination.with_name(f"{destination.name}.replaced-{task.task_id}")
        if backup_path.exists():
            raise FileExistsError(f"Output backup already exists; refusing to overwrite it: {backup_path}")
        destination.rename(backup_path)

    try:
        # Keep dispatch in the database transaction. The monitoring loop will
        # publish it only after the transaction commits.
        task.status = "dispatch_pending"
        task.error = None
        task.started_at = None
        task.completed_at = None
    except Exception:
        task.status = "waiting_for_operator"
        task.error = f"{OUTPUT_CONFLICT_PREFIX}{destination}"
        if backup_path is not None and backup_path.exists() and not destination.exists():
            backup_path.rename(destination)
        raise

    if backup_path is not None:
        _event(
            db,
            task,
            "output_replaced",
            f"Previous output preserved at {backup_path}; new task will write to {destination}.",
        )
    exp.status = "running"
    exp.control_command = "run"
    return task


def _status_file(task: Task) -> Path:
    cfg=load_config(); status_dir=STATUS_DIRECTORY
    return SHARED_ROOT / status_dir / str(task.machine.machine_id if task.machine else '') / f'{task.task_id}.json'

def _instruction_file(task: Task) -> Path:
    cfg=load_config(); instruction_dir=INSTRUCTION_DIRECTORY
    return SHARED_ROOT / instruction_dir / str(task.machine.machine_id if task.machine else '') / f'{task.task_id}.json'

def _read_json(path: Path):
    try: return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError): return None

def _parse_dt(value):
    if not value: return None
    try:
        dt=value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace('Z','+00:00'))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (ValueError, TypeError): return None


def _heartbeat_is_fresh(timestamp: datetime | None, now: datetime, stale_seconds: int) -> bool:
    if timestamp is None:
        return False
    age = now - timestamp
    future_tolerance = timedelta(seconds=HEARTBEAT_FUTURE_TOLERANCE_SECONDS)
    return -future_tolerance <= age <= timedelta(seconds=stale_seconds)

def _alive_value(value):
    """Interpret legacy boolean heartbeat fields."""
    if isinstance(value, str):
        return value.strip().lower() in {'alive', 'true', 'online', 'yes', '1'}
    return value is True or value == 1


def _heartbeat_state(data: dict[str, Any], *, instrument: bool) -> bool | None:
    """Read both legacy alive flags and the state values published by stations."""
    if 'alive' in data:
        return _alive_value(data['alive'])
    if 'is_alive' in data:
        return _alive_value(data['is_alive'])

    state = str(data.get('state') or '').strip().lower()
    if not state:
        return None
    if state in {'offline', 'disconnected', 'stopped', 'unavailable'}:
        return False
    if state in {'online', 'alive', 'ready', 'idle', 'available', 'connected',
                 'busy', 'running', 'waiting_for_operator', 'starting'}:
        return True
    return None


def _instrument_status(alive: bool | None, state: str, fresh: bool, has_timestamp: bool) -> str:
    """Keep station liveness distinct from the physical instrument's readiness."""
    if not fresh:
        return 'offline' if has_timestamp else 'unknown'
    if state == 'unavailable':
        return 'unavailable'
    if state in {'fault', 'error'}:
        return 'error'
    if alive is False:
        return 'offline'
    if alive is True:
        return 'online'
    return 'unknown'


def _sync_station_registry(db: Session) -> None:
    """Synchronise configured stations/instruments into SQLite without deleting records.

    orchestration_config.yaml is the registration source of truth. Heartbeat files
    only report liveness; they do not implicitly register arbitrary unknown IDs.
    """
    stations = _station_dirs()
    for machine_id, station in stations.items():
        if not isinstance(station, dict):
            continue
        machine_id = str(machine_id).strip()
        if not machine_id:
            continue

        machine = db.query(Machine).filter_by(machine_id=machine_id).first()
        machine_name = str(station.get('name') or machine_id.replace('-', ' ').title())
        if machine is None:
            machine = Machine(
                machine_id=machine_id,
                name=machine_name,
                description='SDL instrument station',
                location='Laboratory',
                status='unknown',
                is_online=None,
            )
            db.add(machine)
            db.flush()
        else:
            machine.name = machine_name

        configured_instruments = station.get('instruments') or []
        if isinstance(configured_instruments, dict):
            instrument_items = list(configured_instruments.items())
        else:
            instrument_items = [(item, {}) for item in configured_instruments]

        for item in instrument_items:
            if isinstance(item, tuple) and len(item) == 2:
                instrument_id, details = item
            else:
                instrument_id, details = item, {}
            if not isinstance(instrument_id, str):
                continue
            instrument_id = instrument_id.strip()
            if not instrument_id:
                continue
            details = details if isinstance(details, dict) else {}
            instrument = db.query(Instrument).filter_by(instrument_id=instrument_id).first()
            instrument_name = str(
                details.get('name') or instrument_id.replace('_', ' ').replace('-', ' ').title()
            )
            if instrument is None:
                instrument = Instrument(
                    instrument_id=instrument_id,
                    name=instrument_name,
                    instrument_type=details.get('instrument_type') or details.get('type'),
                    status='unknown',
                    machine_id=machine.id,
                )
                db.add(instrument)
            else:
                instrument.name = instrument_name
                if details.get('instrument_type') or details.get('type'):
                    instrument.instrument_type = details.get('instrument_type') or details.get('type')
                instrument.machine_id = machine.id


def _apply_heartbeat(db: Session):
    hbroot = SHARED_ROOT / HEARTBEAT_DIRECTORY
    stale = int(HEARTBEAT_STALE_SECONDS)
    now = utcnow()
    combined = _read_json(hbroot / 'heartbeat.json') or _read_json(hbroot / 'status.json') or {}
    machine_map = combined.get('machines', {}) if isinstance(combined, dict) else {}
    instrument_map = combined.get('instruments', {}) if isinstance(combined, dict) else {}

    for machine in db.query(Machine).all():
        data = (
            _read_json(hbroot / 'machines' / f'{machine.machine_id}.json')
            or _read_json(hbroot / f'{machine.machine_id}.json')
            or machine_map.get(machine.machine_id)
        )
        if not isinstance(data, dict):
            previous = _parse_dt(machine.last_heartbeat)
            if previous:
                machine.is_online = _heartbeat_is_fresh(previous, now, stale)
                machine.status = 'online' if machine.is_online else 'offline'
            continue

        ts = _parse_dt(data.get('timestamp') or data.get('last_seen') or data.get('updated_at'))
        alive = _heartbeat_state(data, instrument=False)
        fresh = _heartbeat_is_fresh(ts, now, stale)
        machine.last_heartbeat = ts
        machine.is_online = bool(alive is True and fresh)
        machine.status = 'online' if machine.is_online else ('offline' if alive is not None or ts else 'unknown')
        if data.get('hostname'):
            machine.hostname = str(data['hostname'])

    for instrument in db.query(Instrument).all():
        if not instrument.instrument_id:
            continue
        data = (
            _read_json(hbroot / 'instruments' / f'{instrument.instrument_id}.json')
            or _read_json(hbroot / f'{instrument.instrument_id}.json')
            or instrument_map.get(instrument.instrument_id)
        )
        if not isinstance(data, dict) and instrument.machine:
            station_data = (
                _read_json(hbroot / 'machines' / f'{instrument.machine.machine_id}.json')
                or _read_json(hbroot / f'{instrument.machine.machine_id}.json')
            )
            if station_data and isinstance(station_data.get('instruments'), dict):
                data = station_data['instruments'].get(instrument.instrument_id)

        if not isinstance(data, dict):
            previous = _parse_dt(instrument.last_heartbeat)
            if previous:
                instrument.is_alive = _heartbeat_is_fresh(previous, now, stale)
                instrument.status = 'online' if instrument.is_alive else 'offline'
            continue

        ts = _parse_dt(data.get('timestamp') or data.get('last_seen') or data.get('updated_at'))
        alive = _heartbeat_state(data, instrument=True)
        fresh = _heartbeat_is_fresh(ts, now, stale)
        instrument.last_heartbeat = ts
        instrument.is_alive = bool(alive is True and fresh)
        instrument.heartbeat_message = str(data.get('message') or '').strip() or None
        state = str(data.get('state') or '').strip().lower()

        # A fresh station heartbeat and an available instrument are separate
        # facts. Preserve the station-reported health state instead of turning
        # a live agent with an unavailable camera into an "offline" instrument.
        instrument.status = _instrument_status(alive, state, fresh, ts is not None)

    # An instrument agent heartbeat also proves that its host process is alive.
    # This prevents one instrument agent (for example ThorCam) from being the
    # single point of failure for the shared machine heartbeat.
    for machine in db.query(Machine).all():
        live_instruments = [
            instrument for instrument in machine.instruments
            if instrument.is_alive is True
        ]
        if live_instruments:
            machine.is_online = True
            machine.status = "online"
            latest = max(
                (_parse_dt(item.last_heartbeat) for item in live_instruments if item.last_heartbeat),
                default=None,
            )
            if latest and (
                not machine.last_heartbeat
                or latest > _parse_dt(machine.last_heartbeat)
            ):
                machine.last_heartbeat = latest

def _sync_task_status(db: Session, task: Task):
    path=_status_file(task); data=_read_json(path)
    if not data or data.get('task_id') != task.task_id: return False
    if data.get('machine_id') and task.machine and data['machine_id'] != task.machine.machine_id: return False
    # Stations currently publish task lifecycle under "status"; accept both
    # "state" (legacy/future protocol) and "status" to keep the file contract compatible.
    state=str(data.get('state') or data.get('status') or '').strip().lower()
    if state not in {'waiting_for_station','dispatch_pending','dispatching','pending','waiting_for_operator','running','blocked','completed','failed','cancelled'}: return False
    # A task attempt is immutable once terminal. This prevents a stale status
    # file from resurrecting an attempt after the operator has retried or skipped it.
    if task.status in {'completed', 'failed', 'cancelled'} and state != task.status:
        return False
    changed=state != task.status
    if changed:
        old=task.status; task.status=state; _event(db,task,f'{old}_to_{state}',data.get('detail') or data.get('message'))
    if state=='running' and not task.started_at: task.started_at=_parse_dt(data.get('started_at')) or utcnow()
    if state in {'completed','failed'}:
        task.completed_at=_parse_dt(data.get('completed_at')) or _parse_dt(data.get('updated_at')) or utcnow()
    # Stations currently include their execution details under `result`. Normalize
    # path-like values into the canonical Task.output_files field while accepting
    # the explicit output_files/output_paths contract from newer agents.
    outputs = data.get('output_files') or data.get('output_paths')
    if outputs is None and isinstance(data.get('result'), dict):
        result = data['result']
        outputs = result.get('output_files') or result.get('output_paths')
        if outputs is None:
            outputs = [
                str(value)
                for key, value in result.items()
                if (key.endswith('_path') or key == 'output_file') and isinstance(value, str)
            ]
    if isinstance(outputs, str):
        outputs = [outputs]
    if outputs is not None:
        task.output_files = outputs
    if data.get('error') is not None: task.error=json.dumps(data.get('error')) if not isinstance(data.get('error'),str) else data.get('error')
    return changed

def _create_next_task(db: Session, exp: Experiment):
    if exp.status != "running":
        return
    doc, steps = parse_experiment_yaml(exp.source_yaml or "")
    existing = db.query(Task).filter(Task.experiment_id == exp.id).order_by(Task.id).all()
    if existing and existing[-1].status in {"waiting_for_station", "dispatch_pending", "dispatching"}:
        waiting_task = existing[-1]
        if (
            waiting_task.status == "waiting_for_station"
            and _station_is_ready(
                db,
                waiting_task.machine.machine_id if waiting_task.machine else "",
                waiting_task.instrument_id,
            )
        ):
            waiting_task.status = "dispatch_pending"
            _event(
                db,
                waiting_task,
                "station_ready",
                "Station heartbeat is ready; dispatch intent committed for publication.",
            )
        return

    if exp.retry_step_index is not None:
        next_index = exp.retry_step_index
    else:
        if existing and existing[-1].status != "completed":
            return
        next_index = exp.current_step_index
    if next_index >= len(steps):
        exp.status = "completed"
        return

    step = steps[next_index]
    machine = db.query(Machine).filter_by(machine_id=step["machine_id"]).first()
    if not machine:
        machine = Machine(
            machine_id=step["machine_id"],
            name=step["machine_id"].replace("-", " ").title(),
            status="unknown",
        )
        db.add(machine)
        db.flush()

    experiment_type = str(
        step.get("experiment_type")
        or ("rgb" if str(step.get("operation") or "").lower() == "camera.capture" else step["step_id"].lower())
    )
    destination = _task_output_destination(exp, experiment_type)
    destination_path = _destination_path(destination)
    task_id = f"task-{exp.experiment_id}-{next_index + 1:03d}-{uuid.uuid4().hex[:8]}"

    instrument_id = _resolve_step_instrument(step)
    if not instrument_id:
        raise ValueError(
            "No configured instrument matches workflow technique "
            f"'{step['step_id']}' on station '{step['machine_id']}'. "
            "Check the station instruments list and technique mapping in orchestration_config.yaml."
        )

    # Check instrument reservation before creating either a normal task or an
    # output-conflict decision. The conflict task itself then reserves the
    # physical instrument while the operator decides what to do.
    if not _instrument_is_available(db, instrument_id, machine.id):
        return

    parameters = dict(step.get("parameters") or {})
    if str(step.get("operation") or "").lower() != "camera.capture":
        parameters.setdefault("output_path", destination)

    output_exists = destination_path.exists()
    if output_exists and destination_path.is_dir():
        try:
            # Empty folders left by interrupted captures are safe to reuse.
            output_exists = next(destination_path.iterdir(), None) is not None
        except OSError:
            # Fail closed when the shared folder cannot be inspected.
            output_exists = True

    station_ready = _station_is_ready(db, step["machine_id"], instrument_id)
    task = Task(
        task_id=task_id,
        step_id=step["step_id"],
        name=step["name"],
        task_type=step["operation"],
        operation=step["operation"],
        parameters=parameters,
        destination=destination,
        status=(
            "waiting_for_operator" if output_exists
            else ("dispatch_pending" if station_ready else "waiting_for_station")
        ),
        error=f"{OUTPUT_CONFLICT_PREFIX}{destination_path}" if output_exists else None,
        machine_id=machine.id,
        instrument_id=instrument_id,
        experiment_id=exp.id,
    )
    db.add(task)
    db.flush()
    exp.current_step_index = max(exp.current_step_index, next_index + 1)
    exp.retry_step_index = None

    if output_exists:
        message = f"Output directory already exists: {destination_path}"
        _event(db, task, "output_conflict", message)
        exp.status = "needs_attention"
        if exp.campaign is not None:
            exp.campaign.status = "needs_attention"
            exp.campaign.current_experiment_id = exp.experiment_id
        return

    if not station_ready:
        _event(
            db,
            task,
            "waiting_for_station",
            "Task queued but not issued because the target station or instrument has no fresh heartbeat.",
        )
    else:
        _event(
            db,
            task,
            "dispatch_pending",
            "Task and dispatch intent will be committed before publishing the station instruction.",
        )

def _refresh_demo_heartbeats():
    if not load_config().get('settings', {}).get('demo_mode_enabled', False): return
    now=utcnow().isoformat(); hb=SHARED_ROOT / HEARTBEAT_DIRECTORY
    _atomic_json(hb/'machines'/'DEMO-PC.json', {'timestamp': now, 'alive': True})
    for instrument_id in ('DEMO-INSTRUMENT', 'DEMO-INSTRUMENT-A', 'DEMO-INSTRUMENT-B'):
        _atomic_json(
            hb/'instruments'/f'{instrument_id}.json',
            {'timestamp': now, 'alive': True},
        )

def _select_campaign_current(campaign: Campaign, ordered: list[Experiment]):
    """Keep the legacy current-experiment pointer useful with multiple active experiments.

    A failed experiment takes priority so the existing campaign failure panel and
    retry/skip actions continue to refer to the experiment needing operator input.
    Otherwise, point to the earliest unfinished experiment.
    """
    current = next((exp for exp in ordered if exp.status == 'needs_attention'), None)
    if current is None:
        current = next(
            (exp for exp in ordered if exp.status not in ('completed', 'skipped', 'stopped', 'aborted')),
            None,
        )
    campaign.current_experiment_id = current.experiment_id if current else None
    return current


def _safe_create_next_task(db: Session, exp: Experiment) -> bool:
    """Keep one malformed experiment from rolling back unrelated scheduling."""
    try:
        with db.begin_nested():
            _create_next_task(db, exp)
        if exp.scheduler_error:
            exp.scheduler_error = None
        return True
    except Exception as exc:
        error_message = f"{type(exc).__name__}: {exc}"
        logging.exception(
            "Scheduler isolated experiment %s after a workflow error: %s",
            exp.experiment_id,
            error_message,
        )
        exp.status = "needs_attention"
        exp.control_command = "scheduler_error"
        exp.scheduler_error = error_message
        return False


def _campaign_failed_experiment(db: Session, ordered: list[Experiment]):
    """Return and mark the first experiment whose latest task needs intervention."""
    for exp in ordered:
        if exp.status == 'needs_attention':
            return exp
        if exp.status not in ('running', 'paused') or exp.retry_step_index is not None:
            continue
        latest = (
            db.query(Task)
            .filter(Task.experiment_id == exp.id)
            .order_by(Task.id.desc())
            .first()
        )
        if latest and latest.status in ('failed', 'blocked', 'cancelled'):
            exp.status = 'needs_attention'
            return exp
    return None


def orchestration_tick():
    _refresh_demo_heartbeats()
    db=SessionLocal()
    try:
        _sync_station_registry(db)
        _apply_heartbeat(db)
        tasks=db.query(Task).all()
        for task in tasks:
            _sync_task_status(db, task)

        # SessionLocal uses autoflush=False. Persist synchronized terminal task
        # states to the transaction before checking instrument reservations,
        # otherwise SQL reservation queries still see the previous active state.
        db.flush()

        campaigns = db.query(Campaign).filter(Campaign.status.in_(['running', 'paused'])).all()
        campaign_experiment_ids = set()
        for campaign in campaigns:
            ordered = (
                db.query(Experiment)
                .filter(Experiment.campaign_id == campaign.id)
                .order_by(Experiment.campaign_order)
                .all()
            )
            campaign_experiment_ids.update(item.id for item in ordered)

            # A paused campaign continues monitoring already-issued station tasks,
            # but never issues the next workflow step.
            if campaign.status == 'paused':
                failed = _campaign_failed_experiment(db, ordered)
                if failed is not None:
                    campaign.status = 'needs_attention'
                _select_campaign_current(campaign, ordered)
                continue

            # Preserve the campaign's conservative failure policy: detect a task
            # failure before issuing any new work for any experiment in this campaign.
            failed = _campaign_failed_experiment(db, ordered)
            if failed is not None:
                campaign.status = 'needs_attention'
                campaign.current_experiment_id = failed.experiment_id
                continue

            # Each experiment advances independently but sequentially. The shared
            # instrument reservation guard decides which next steps can be issued.
            for exp in ordered:
                if exp.status in ('queued', 'ready', 'planned'):
                    exp.status = 'running'
                if exp.status == 'running':
                    if not _safe_create_next_task(db, exp):
                        campaign.status = "needs_attention"
                        campaign.current_experiment_id = exp.experiment_id
                        break
                # A conflict discovered during this tick is an operator gate for
                # the whole campaign. Do not issue later experiment tasks in this tick.
                if campaign.status == 'needs_attention':
                    break

            if all(exp.status in ('completed', 'skipped', 'stopped', 'aborted') for exp in ordered):
                campaign.status = 'completed'
                campaign.current_experiment_id = None
            else:
                _select_campaign_current(campaign, ordered)

        for exp in db.query(Experiment).all():
            if exp.campaign_id is not None or exp.id in campaign_experiment_ids:
                continue
            if exp.status == 'running':
                exp_tasks = db.query(Task).filter(Task.experiment_id == exp.id).order_by(Task.id).all()
                latest = exp_tasks[-1] if exp_tasks else None
                if latest and latest.status in ('failed', 'blocked', 'cancelled') and exp.retry_step_index is None:
                    exp.status = 'needs_attention'
                else:
                    _safe_create_next_task(db, exp)
        db.commit()
        _dispatch_pending_instructions()
        _update_all_experiment_progress(db)
    except Exception:
        db.rollback(); raise
    finally:
        db.close()

def start_monitor():
    import asyncio, logging
    async def runner():
        while True:
            try: await asyncio.to_thread(orchestration_tick)
            except Exception: logging.exception('Orchestration/heartbeat polling cycle failed')
            await asyncio.sleep(MONITOR_INTERVAL_SECONDS)
    return runner()
