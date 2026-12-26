from __future__ import annotations
import json
import hashlib
import re
import uuid
from pathlib import Path
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session
from sqlalchemy import func
import yaml

from app.database.session import get_db
from app.models import Campaign, Experiment, Task, TaskEvent
from app.services_orchestration import (
    SHARED_ROOT,
    ACTIVE_TASK_STATUSES,
    has_output_conflict_marker,
    is_output_conflict_task,
    output_conflict_message,
    parse_experiment_yaml,
    resolve_output_conflict,
    cancel_unissued_task,
    utcnow,
)
from app.core.config import APP_CONFIG, OUTPUT_DIRECTORY

router = APIRouter()

class OutputConflictResolution(BaseModel):
    decision: str


def _campaign_root() -> Path:
    return Path(APP_CONFIG.get("paths", {}).get("campaigns_root") or SHARED_ROOT).expanduser()

def _safe_campaign_data_root(value: str | None, fallback: Path) -> Path:
    """Resolve an experiment data root and reject paths outside shared storage."""
    candidate = Path(value) if value else fallback
    if not candidate.is_absolute():
        candidate = SHARED_ROOT / candidate
    root = Path(SHARED_ROOT).resolve()
    resolved = candidate.resolve()
    if resolved == root or root not in resolved.parents:
        raise ValueError(f"Experiment data path is outside shared_root: {candidate}")
    return resolved


def _source_campaign_runs(db: Session, source_campaign_id: str) -> list[Campaign]:
    """Find all execution records belonging to one Campaign Manager source campaign."""
    return (
        db.query(Campaign)
        .filter(
            (Campaign.source_campaign_id == source_campaign_id)
            | (Campaign.campaign_id == source_campaign_id)
        )
        .order_by(Campaign.id.asc())
        .all()
    )


def _experiment_payload(exp: Experiment, db: Session):
    tasks = db.query(Task).filter(Task.experiment_id == exp.id).order_by(Task.id).all()
    try:
        _, steps = parse_experiment_yaml(exp.source_yaml or "")
        planned = [{"step_id": s["step_id"], "name": s["name"], "operation": s["operation"], "machine_id": s["machine_id"]} for s in steps]
    except Exception:
        planned = []
    return {
        "id": exp.id, "experiment_id": exp.experiment_id, "source_experiment_id": exp.source_experiment_id,
        "name": exp.name, "status": exp.status, "campaign_id": exp.campaign.campaign_id if exp.campaign else None,
        "campaign_order": exp.campaign_order, "control_command": exp.control_command,
        "current_step_index": exp.current_step_index, "scheduler_error": exp.scheduler_error,
        "planned_steps": planned,
        "tasks": [{
            "id": t.id, "task_id": t.task_id, "experiment_id": exp.experiment_id,
            "step_id": t.step_id, "name": t.name,
            "operation": t.operation or t.task_type, "status": t.status,
            "machine_id": t.machine.machine_id if t.machine else None,
            "machine_name": t.machine.name if t.machine else None,
            "instrument_id": t.instrument_id,
            "destination": t.destination,
            "error": output_conflict_message(t) or t.error,
            "output_conflict": is_output_conflict_task(t),
            "output_files": t.output_files,
            "created_at": t.created_at.isoformat() if t.created_at else None,
            "started_at": t.started_at.isoformat() if t.started_at else None,
            "completed_at": t.completed_at.isoformat() if t.completed_at else None,
        } for t in tasks]
    }

def serialize_campaign(campaign: Campaign, db: Session):
    base_query = db.query(Experiment).filter(Experiment.campaign_id == campaign.id)
    status_counts = dict(
        db.query(Experiment.status, func.count(Experiment.id))
        .filter(Experiment.campaign_id == campaign.id)
        .group_by(Experiment.status)
        .all()
    )
    total = sum(status_counts.values())
    counts = {
        "total": total,
        "completed": status_counts.get("completed", 0),
        "running": status_counts.get("running", 0),
        "failed": status_counts.get("needs_attention", 0),
        "skipped": status_counts.get("skipped", 0),
        "stopped": status_counts.get("stopped", 0) + status_counts.get("aborted", 0),
        "remaining": (
            total
            - status_counts.get("completed", 0)
            - status_counts.get("skipped", 0)
            - status_counts.get("stopped", 0)
            - status_counts.get("aborted", 0)
        ),
    }
    current = None
    current_failure = None
    current_detail = None
    upcoming = []
    current_exp = None
    if campaign.current_experiment_id:
        current_exp = db.query(Experiment).filter_by(experiment_id=campaign.current_experiment_id).first()
        if current_exp:
            current = {
                "experiment_id": current_exp.experiment_id,
                "source_experiment_id": current_exp.source_experiment_id,
                "name": current_exp.name,
                "status": current_exp.status,
                "campaign_order": current_exp.campaign_order,
            }
            failed_task = db.query(Task).filter(Task.experiment_id == current_exp.id).order_by(Task.id.desc()).first()
            if (
                campaign.status == "needs_attention"
                and current_exp.status == "needs_attention"
                and current_exp.scheduler_error
            ):
                current_failure = {
                    "kind": "scheduler_error",
                    "experiment_id": current_exp.experiment_id,
                    "source_experiment_id": current_exp.source_experiment_id,
                    "experiment_name": current_exp.name,
                    "task_id": failed_task.task_id if failed_task else "",
                    "step_id": None,
                    "task_name": "Scheduler",
                    "destination": None,
                    "error": current_exp.scheduler_error,
                    "status": current_exp.status,
                }
            elif (
                campaign.status == "needs_attention"
                and current_exp.status == "needs_attention"
                and failed_task
                and (
                    failed_task.status in ("failed", "blocked", "cancelled")
                    or is_output_conflict_task(failed_task)
                )
            ):
                output_conflict = is_output_conflict_task(failed_task)
                current_failure = {
                    "kind": "output_conflict" if output_conflict else "task_failure",
                    "experiment_id": current_exp.experiment_id,
                    "source_experiment_id": current_exp.source_experiment_id,
                    "experiment_name": current_exp.name,
                    "task_id": failed_task.task_id,
                    "step_id": failed_task.step_id,
                    "task_name": failed_task.name,
                    "destination": failed_task.destination,
                    "error": output_conflict_message(failed_task) or failed_task.error,
                    "status": failed_task.status,
                }
            current_detail = _experiment_payload(current_exp, db)
    next_query = base_query.filter(Experiment.status.notin_(["completed", "skipped", "stopped", "aborted"]))
    if current_exp is not None:
        next_query = next_query.filter(Experiment.campaign_order > current_exp.campaign_order)
    upcoming = [
        {"experiment_id": e.experiment_id, "source_experiment_id": e.source_experiment_id,
         "name": e.name, "status": e.status, "campaign_order": e.campaign_order}
        for e in next_query.order_by(Experiment.campaign_order).limit(3).all()
    ]
    return {
        "id": campaign.id,
        "campaign_id": campaign.campaign_id,
        "source_campaign_id": campaign.source_campaign_id or campaign.campaign_id,
        "run_number": campaign.run_number or 1,
        "name": campaign.name,
        "description": campaign.description,
        "status": campaign.status,
        "current_experiment_id": campaign.current_experiment_id,
        "current_experiment": current,
        "current_experiment_detail": current_detail,
        "current_failure": current_failure,
        "failure_policy": campaign.failure_policy,
        "stop_reason": campaign.stop_reason,
        "created_at": campaign.created_at.isoformat() if campaign.created_at else None,
        "counts": counts,
        "upcoming_experiments": upcoming,
    }

def _set_campaign_pointer(db: Session, campaign: Campaign):
    experiments = (
        db.query(Experiment)
        .filter(Experiment.campaign_id == campaign.id)
        .order_by(Experiment.campaign_order)
        .all()
    )
    current = next((exp for exp in experiments if exp.status == "needs_attention"), None)
    if current is None:
        current = next(
            (exp for exp in experiments if exp.status not in ("completed", "skipped", "stopped", "aborted")),
            None,
        )
    campaign.current_experiment_id = current.experiment_id if current else None
    return current


class CampaignImport(BaseModel):
    # campaign_folder is preferred; campaign_id remains accepted for API compatibility.
    campaign_folder: str | None = None
    campaign_id: str | None = None
    # new_folder preserves old data; replace_existing backs it up before reusing the path.
    output_policy: str = "new_folder"


def _campaign_files(folder: Path):
    master_path = folder / "campaign_master.yaml"
    if not master_path.is_file():
        master_path = folder / "experiment_setup.yaml"
    manifest_path = folder / "experiments" / "generation_manifest.yaml"
    return master_path, manifest_path


def _campaign_metadata(folder: Path):
    master_path, manifest_path = _campaign_files(folder)
    if not master_path.is_file() or not manifest_path.is_file():
        return None
    master = yaml.safe_load(master_path.read_text(encoding="utf-8")) or {}
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8")) or {}
    if not isinstance(master, dict) or not isinstance(manifest, dict):
        raise ValueError("Campaign master and generation manifest must contain YAML mappings.")
    meta = master.get("campaign") or {}
    if not isinstance(meta, dict):
        raise ValueError("The campaign section in campaign_master.yaml must be a mapping.")
    campaign_id = str(
        meta.get("id")
        or meta.get("campaign_id")
        or master.get("campaign_id")
        or manifest.get("campaign_id")
        or folder.name
    ).strip()
    campaign_name = str(
        meta.get("campaign_name")
        or meta.get("name")
        or master.get("campaign_name")
        or folder.name
    ).strip()
    return master_path, manifest_path, master, manifest, meta, campaign_id, campaign_name


def _safe_campaign_dir(folder_name: str) -> Path:
    import re

    if (
        not folder_name
        or folder_name in {".", ".."}
        or folder_name.endswith(".")
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{1,179}", folder_name)
    ):
        raise HTTPException(422, "Campaign folder name contains unsupported characters.")
    root = _campaign_root().resolve()
    raw_candidate = root / folder_name
    if raw_candidate.is_symlink():
        raise HTTPException(404, f"Campaign folder '{folder_name}' was not found under configured campaigns_root.")
    candidate = raw_candidate.resolve()
    if root not in candidate.parents or not candidate.is_dir():
        raise HTTPException(404, f"Campaign folder '{folder_name}' was not found under configured campaigns_root.")
    return candidate


def _resolve_campaign_dir(selector: str) -> Path:
    """Resolve either a descriptive folder name or a stable campaign ID.

    Folder names are preferred. Stable-ID lookup preserves compatibility with
    older API clients that only know the campaign ID from campaign metadata.
    """
    try:
        return _safe_campaign_dir(selector)
    except HTTPException as direct_error:
        if direct_error.status_code != 404:
            raise

    root = _campaign_root().resolve()
    matches = []
    try:
        entries = list(root.iterdir())
    except OSError:
        raise HTTPException(503, "Could not read campaign folders from configured campaigns_root.")

    for entry in entries:
        if entry.is_symlink() or not entry.is_dir():
            continue
        try:
            metadata = _campaign_metadata(entry)
        except Exception:
            continue
        if metadata and metadata[5] == selector:
            matches.append(entry.resolve())

    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise HTTPException(409, f"More than one campaign folder declares campaign ID '{selector}'.")
    raise HTTPException(404, f"No campaign folder or stable campaign ID '{selector}' was found.")


def _manifest_experiment_entries(manifest: dict):
    """Return normalized manifest entries, supporting both new and legacy layouts."""
    entries = manifest.get("experiments")
    if isinstance(entries, list) and entries:
        normalized = []
        for item in entries:
            if not isinstance(item, dict):
                raise ValueError("Every generation_manifest.experiments item must be a mapping.")
            normalized.append({
                "experiment_id": item.get("experiment_id"),
                "experiment_name": item.get("experiment_name"),
                "directory": item.get("directory"),
                "setup_file": item.get("setup_file") or "experiment_setup.yaml",
            })
        return normalized

    experiment_ids = manifest.get("experiment_ids") or []
    experiment_names = manifest.get("experiment_names") or []
    if not isinstance(experiment_ids, list) or not experiment_ids:
        raise ValueError("Generation manifest contains no experiments or experiment_ids.")
    if not isinstance(experiment_names, list):
        experiment_names = []
    normalized = []
    for index, experiment_id in enumerate(experiment_ids):
        normalized.append({
            "experiment_id": experiment_id,
            "experiment_name": (
                experiment_names[index]
                if index < len(experiment_names) and experiment_names[index]
                else None
            ),
            # Older/newer transitional manifests may omit the directory map.
            # The importer then checks the stable ID directory followed by
            # the descriptive name directory.
            "directory": None,
            "setup_file": "experiment_setup.yaml",
        })
    return normalized


def _safe_experiment_setup(experiments_root: Path, directory: str, setup_file: str) -> Path:
    import re

    safe_component = r"[A-Za-z0-9][A-Za-z0-9_.-]{1,179}"
    if (
        not re.fullmatch(safe_component, directory)
        or directory in {".", ".."}
        or directory.endswith(".")
    ):
        raise ValueError(f"Unsupported experiment directory in generation manifest: {directory!r}")
    if (
        not re.fullmatch(safe_component, setup_file)
        or setup_file in {".", ".."}
        or setup_file.endswith(".")
    ):
        raise ValueError(f"Unsupported experiment setup filename: {setup_file!r}")

    experiment_dir = experiments_root / directory
    if experiment_dir.is_symlink():
        raise ValueError(f"Experiment directory must not be a symbolic link: {directory}")
    resolved_root = experiments_root.resolve()
    resolved_dir = experiment_dir.resolve()
    if resolved_dir.parent != resolved_root or not resolved_dir.is_dir():
        raise ValueError(f"Experiment directory is missing or outside the campaign: {directory}")
    source_path = resolved_dir / setup_file
    if source_path.is_symlink() or not source_path.is_file():
        raise ValueError(f"Missing experiment setup: experiments/{directory}/{setup_file}")
    resolved_path = source_path.resolve()
    if resolved_path.parent != resolved_dir:
        raise ValueError(f"Experiment setup file resolves outside its experiment directory: {setup_file}")
    return resolved_path


@router.get("")
def list_campaigns(db: Session = Depends(get_db)):
    return [serialize_campaign(c, db) for c in db.query(Campaign).order_by(Campaign.created_at.desc()).all()]


@router.post("/import", status_code=201)
def import_campaign(payload: CampaignImport, db: Session = Depends(get_db)):
    selector = str(payload.campaign_folder or payload.campaign_id or "").strip()
    if not selector:
        raise HTTPException(422, "Provide campaign_folder (preferred) or campaign_id.")
    if payload.output_policy not in ("new_folder", "replace_existing"):
        raise HTTPException(422, "output_policy must be 'new_folder' or 'replace_existing'.")

    folder = _resolve_campaign_dir(selector)
    metadata = _campaign_metadata(folder)
    if metadata is None:
        raise HTTPException(422, "Campaign must contain campaign_master.yaml and experiments/generation_manifest.yaml.")

    master_path, manifest_path, master, manifest, meta, source_campaign_id, campaign_name = metadata
    try:
        manifest_campaign_id = str(manifest.get("campaign_id") or source_campaign_id).strip()
        if manifest_campaign_id != source_campaign_id:
            raise ValueError("Campaign ID differs between campaign master YAML and generation manifest.")

        entries = _manifest_experiment_entries(manifest)
        experiments_root = folder / "experiments"
        prepared = []
        source_ids = set()
        directories = set()
        for order, entry in enumerate(entries, 1):
            source_id = str(entry.get("experiment_id") or "").strip()
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", source_id):
                raise ValueError(f"Unsupported experiment ID in generation manifest: {source_id!r}")
            if source_id in source_ids:
                raise ValueError(f"Generation manifest contains duplicate experiment ID: {source_id}")
            source_ids.add(source_id)

            setup_file = str(entry.get("setup_file") or "experiment_setup.yaml").strip()
            declared_directory = str(entry.get("directory") or "").strip()
            if declared_directory:
                directory_candidates = [declared_directory]
            else:
                directory_candidates = [source_id]
                if entry.get("experiment_name"):
                    directory_candidates.append(str(entry["experiment_name"]).strip())

            source_path = None
            directory = None
            directory_errors = []
            for candidate_directory in directory_candidates:
                try:
                    source_path = _safe_experiment_setup(
                        experiments_root, candidate_directory, setup_file
                    )
                    directory = candidate_directory
                    break
                except ValueError as exc:
                    directory_errors.append(str(exc))
            if source_path is None or directory is None:
                detail = "; ".join(directory_errors)
                raise ValueError(
                    f"Could not resolve setup directory for experiment {source_id}: {detail}"
                )
            if directory in directories:
                raise ValueError(f"Generation manifest maps more than one experiment to directory: {directory}")
            directories.add(directory)

            source_yaml = source_path.read_text(encoding="utf-8")
            doc = yaml.safe_load(source_yaml) or {}
            if not isinstance(doc, dict):
                raise ValueError(f"Experiment setup must contain a YAML mapping: {source_path}")
            yaml_experiment_id = str(doc.get("experiment_id") or "").strip()
            if yaml_experiment_id != source_id:
                raise ValueError(
                    f"Experiment ID mismatch in {source_path}: the YAML declares "
                    f"{yaml_experiment_id!r}, but generation_manifest.yaml lists {source_id!r}."
                )
            doc_campaign_id = str(doc.get("campaign_id") or source_campaign_id).strip()
            if doc_campaign_id != source_campaign_id:
                raise ValueError(f"Experiment {source_id} references another campaign.")

            manifest_name = str(entry.get("experiment_name") or "").strip()
            yaml_name = str(doc.get("experiment_name") or doc.get("name") or "").strip()
            if manifest_name and yaml_name and manifest_name != yaml_name:
                raise ValueError(
                    f"Experiment name mismatch for {source_id}: manifest has {manifest_name!r}, "
                    f"but setup YAML has {yaml_name!r}."
                )
            experiment_name = manifest_name or yaml_name or source_id
            parse_experiment_yaml(source_yaml)
            prepared.append((source_id, experiment_name, source_yaml, order, source_path))
    except Exception as exc:
        raise HTTPException(422, f"Campaign validation failed: {exc}")

    previous_runs = _source_campaign_runs(db, source_campaign_id)
    run_number = max((int(c.run_number or 1) for c in previous_runs), default=0) + 1
    run_token = uuid.uuid4().hex[:8]
    if not previous_runs:
        execution_campaign_id = source_campaign_id
    else:
        execution_campaign_id = f"{source_campaign_id[:65]}__RUN{run_number}_{run_token}"
    if db.query(Campaign).filter_by(campaign_id=execution_campaign_id).first():
        raise HTTPException(409, "Could not allocate a unique campaign execution ID. Refresh and try again.")

    # Reusing old output folders is only safe after all older station tasks have
    # reached terminal states. A stopped workflow may still have work running locally.
    previous_experiments: dict[str, Experiment] = {}
    if previous_runs:
        latest_run = previous_runs[-1]
        previous_experiments = {
            (exp.source_experiment_id or exp.experiment_id): exp
            for exp in db.query(Experiment).filter(Experiment.campaign_id == latest_run.id).all()
        }

    if payload.output_policy == "replace_existing" and previous_runs:
        active_task = (
            db.query(Task)
            .join(Experiment, Task.experiment_id == Experiment.id)
            .filter(
                Experiment.campaign_id.in_([campaign.id for campaign in previous_runs]),
                Task.status.in_(ACTIVE_TASK_STATUSES),
            )
            .first()
        )
        if active_task:
            raise HTTPException(
                409,
                "Cannot reuse existing output folders while a previous campaign run still has an active or blocked station task (including tasks queued or being dispatched). "
                "Wait for station tasks to finish, or choose 'Create a new data folder'.",
            )

    prepared_with_roots = []
    backup_moves: list[tuple[Path, Path]] = []
    try:
        for source_id, experiment_name, source_yaml, order, source_path in prepared:
            runtime_suffix = hashlib.sha256(execution_campaign_id.encode("utf-8")).hexdigest()[:12]
            runtime_id = f"{source_id}__{runtime_suffix}"
            fallback_root = SHARED_ROOT / OUTPUT_DIRECTORY / runtime_id
            previous_exp = previous_experiments.get(source_id)
            if payload.output_policy == "replace_existing" and previous_exp:
                data_root = _safe_campaign_data_root(previous_exp.data_path, fallback_root)
            else:
                data_root = _safe_campaign_data_root(None, fallback_root)
            prepared_with_roots.append(
                (runtime_id, source_id, experiment_name, source_yaml, order, source_path, data_root)
            )

        duplicate_runtime_ids = [
            item[0] for item in prepared_with_roots
            if db.query(Experiment).filter_by(experiment_id=item[0]).first()
        ]
        if duplicate_runtime_ids:
            raise ValueError(
                "Some generated runtime experiment IDs already exist: "
                + ", ".join(duplicate_runtime_ids[:5])
            )

        if payload.output_policy == "replace_existing" and previous_runs:
            seen_roots = set()
            for item in prepared_with_roots:
                data_root = item[-1]
                key = str(data_root)
                if key in seen_roots:
                    continue
                seen_roots.add(key)
                if data_root.exists():
                    backup_root = data_root.with_name(
                        f"{data_root.name}.backup-run{run_number}-{run_token}"
                    )
                    if backup_root.exists():
                        raise FileExistsError(f"Backup destination already exists: {backup_root}")
                    backup_moves.append((data_root, backup_root))
    except Exception as exc:
        raise HTTPException(422, f"Campaign output configuration failed: {exc}")

    moved_roots: list[tuple[Path, Path]] = []
    try:
        # Move old data roots to sibling backups. No files are deleted; failed
        # imports restore any roots already moved.
        for original_root, backup_root in backup_moves:
            original_root.rename(backup_root)
            moved_roots.append((original_root, backup_root))

        campaign = Campaign(
            campaign_id=execution_campaign_id,
            source_campaign_id=source_campaign_id,
            run_number=run_number,
            name=campaign_name or source_campaign_id,
            description=meta.get("objective"),
            yaml_path=str(master_path),
            status="imported",
            execution_order=json.dumps([item[1] for item in prepared_with_roots]),
            failure_policy="pause",
        )
        db.add(campaign)
        db.flush()
        for runtime_id, source_id, experiment_name, source_yaml, order, source_path, data_root in prepared_with_roots:
            db.add(Experiment(
                experiment_id=runtime_id,
                source_experiment_id=source_id,
                name=experiment_name,
                campaign_id=campaign.id,
                campaign_order=order,
                status="queued",
                source_yaml=source_yaml,
                source_path=str(source_path),
                data_path=str(data_root),
                control_command="run",
                current_step_index=0,
            ))
        db.commit()
        db.refresh(campaign)
        return serialize_campaign(campaign, db)
    except Exception as exc:
        db.rollback()
        for original_root, backup_root in reversed(moved_roots):
            try:
                if backup_root.exists() and not original_root.exists():
                    backup_root.rename(original_root)
            except OSError:
                # Preserve the backup even if automatic rollback is blocked by SMB.
                pass
        if isinstance(exc, HTTPException):
            raise
        raise HTTPException(409, f"Campaign re-import failed without replacing previous records: {exc}")


@router.get("/folders")
def list_campaign_folders(db: Session = Depends(get_db)):
    """List importable campaign folders, exposing both folder name and stable ID."""
    root = _campaign_root()
    try:
        root = root.resolve(strict=True)
    except (OSError, RuntimeError):
        raise HTTPException(503, "Configured campaigns_root is not accessible.")
    if not root.is_dir():
        raise HTTPException(503, "Configured campaigns_root is not a directory.")

    imported_runs: dict[str, int] = {}
    for campaign in db.query(Campaign).all():
        source_id = campaign.source_campaign_id or campaign.campaign_id
        imported_runs[source_id] = imported_runs.get(source_id, 0) + 1
    folders = []
    try:
        entries = sorted(root.iterdir(), key=lambda path: path.name.casefold())
    except OSError:
        raise HTTPException(503, "Could not read campaign folders from configured campaigns_root.")

    for folder in entries:
        if folder.is_symlink() or not folder.is_dir():
            continue
        try:
            resolved_folder = folder.resolve(strict=True)
            if resolved_folder.parent != root:
                continue
            metadata = _campaign_metadata(resolved_folder)
            if metadata is None:
                continue
            _, _, _, manifest, _, campaign_id, campaign_name = metadata
            if not (manifest.get("experiments") or manifest.get("experiment_ids")):
                continue
        except Exception:
            continue
        folders.append({
            "folder_name": folder.name,
            "campaign_id": campaign_id,
            "campaign_name": campaign_name,
            "is_imported": imported_runs.get(campaign_id, 0) > 0,
            "imported_runs": imported_runs.get(campaign_id, 0),
        })
    return folders


@router.get("/{campaign_id}")
def get_campaign(campaign_id: str, db: Session = Depends(get_db)):
    campaign = db.query(Campaign).filter_by(campaign_id=campaign_id).first()
    if not campaign: raise HTTPException(404, "Campaign not found.")
    return serialize_campaign(campaign, db)

@router.post("/{campaign_id}/start")
def start_campaign(campaign_id: str, db: Session = Depends(get_db)):
    campaign = db.query(Campaign).filter_by(campaign_id=campaign_id).first()
    if not campaign:
        raise HTTPException(404, "Campaign not found.")
    if campaign.status not in ("imported", "paused"):
        raise HTTPException(409, f"Cannot start campaign in state {campaign.status}.")

    experiments = (
        db.query(Experiment)
        .filter(Experiment.campaign_id == campaign.id)
        .order_by(Experiment.campaign_order)
        .all()
    )
    unfinished = [exp for exp in experiments if exp.status not in ("completed", "skipped", "stopped", "aborted")]
    if not unfinished:
        campaign.status = "completed"
        campaign.current_experiment_id = None
    else:
        campaign.status = "running"
        for exp in unfinished:
            if exp.status in ("queued", "ready", "planned", "paused"):
                exp.status = "running"
                exp.control_command = "run"
        _set_campaign_pointer(db, campaign)
    db.commit()
    return serialize_campaign(campaign, db)


@router.post("/{campaign_id}/pause")
def pause_campaign(campaign_id: str, db: Session = Depends(get_db)):
    campaign = db.query(Campaign).filter_by(campaign_id=campaign_id).first()
    if not campaign or campaign.status != "running":
        raise HTTPException(409, "Only a running campaign can be paused.")
    experiments = db.query(Experiment).filter_by(campaign_id=campaign.id).all()
    for exp in experiments:
        if exp.status == "running":
            exp.status = "paused"
    campaign.status = "paused"
    _set_campaign_pointer(db, campaign)
    db.commit()
    return serialize_campaign(campaign, db)


@router.post("/{campaign_id}/resume")
def resume_campaign(campaign_id: str, db: Session = Depends(get_db)):
    campaign = db.query(Campaign).filter_by(campaign_id=campaign_id).first()
    if not campaign or campaign.status != "paused":
        raise HTTPException(409, "Only a paused campaign can be resumed.")
    experiments = db.query(Experiment).filter_by(campaign_id=campaign.id).all()
    for exp in experiments:
        if exp.status == "paused":
            exp.status = "running"
            exp.control_command = "resume"
    campaign.status = "running"
    _set_campaign_pointer(db, campaign)
    db.commit()
    return serialize_campaign(campaign, db)


@router.post("/{campaign_id}/stop")
def stop_campaign(campaign_id: str, db: Session = Depends(get_db)):
    """Stop scheduling while preserving experiment progress and station task history."""
    campaign = db.query(Campaign).filter_by(campaign_id=campaign_id).first()
    if not campaign:
        raise HTTPException(404, "Campaign not found.")
    if campaign.status in ("completed", "stopped"):
        raise HTTPException(409, f"Campaign is already {campaign.status}.")

    campaign.status = "stopped"
    campaign.stop_reason = "Stopped by operator. Reopen to continue from the saved progress."
    experiments = (
        db.query(Experiment)
        .filter(Experiment.campaign_id == campaign.id)
        .order_by(Experiment.campaign_order)
        .all()
    )
    for exp in experiments:
        if exp.status in ("completed", "skipped", "stopped", "aborted"):
            continue
        latest_task = (
            db.query(Task)
            .filter(Task.experiment_id == exp.id)
            .order_by(Task.id.desc())
            .first()
        )
        # An output-conflict placeholder has not been sent to a station. Cancel
        # it so its temporary instrument reservation is released on Stop.
        if is_output_conflict_task(latest_task):
            latest_task.status = "cancelled"
            latest_task.completed_at = utcnow()
            exp.retry_step_index = max(0, exp.current_step_index - 1)
            db.add(TaskEvent(
                task_id=latest_task.id,
                event_type="output_conflict_cancelled_by_campaign_stop",
                message="Campaign stopped before the operator resolved the existing-output prompt.",
            ))
        else:
            cancel_unissued_task(
                db,
                latest_task,
                "unissued_task_cancelled_by_campaign_stop",
                "Campaign stopped before this task was published to a station.",
            )
        exp.status = "stopped"
        exp.control_command = "stop"
    campaign.current_experiment_id = None
    db.commit()
    return serialize_campaign(campaign, db)


@router.post("/{campaign_id}/reopen")
def reopen_campaign(campaign_id: str, db: Session = Depends(get_db)):
    """Reopen a stopped/legacy-aborted campaign in a paused, recoverable state."""
    campaign = db.query(Campaign).filter_by(campaign_id=campaign_id).first()
    if not campaign:
        raise HTTPException(404, "Campaign not found.")
    if campaign.status not in ("stopped", "aborted"):
        raise HTTPException(409, f"Only a stopped campaign can be reopened (current state: {campaign.status}).")

    experiments = (
        db.query(Experiment)
        .filter(Experiment.campaign_id == campaign.id)
        .order_by(Experiment.campaign_order)
        .all()
    )
    needs_attention = None
    for exp in experiments:
        if exp.status in ("completed", "skipped"):
            continue
        latest_task = (
            db.query(Task)
            .filter(Task.experiment_id == exp.id)
            .order_by(Task.id.desc())
            .first()
        )
        if latest_task and (
            is_output_conflict_task(latest_task)
            or (
                latest_task.status in ("failed", "blocked", "cancelled")
                and not has_output_conflict_marker(latest_task)
            )
        ):
            exp.status = "needs_attention"
            if needs_attention is None:
                needs_attention = exp
        else:
            # Both new recoverable "stopped" states and legacy "aborted"
            # states can be reopened without resetting current_step_index.
            exp.status = "paused"
            exp.control_command = "pause"

    campaign.status = "needs_attention" if needs_attention else "paused"
    campaign.stop_reason = None
    _set_campaign_pointer(db, campaign)
    db.commit()
    return serialize_campaign(campaign, db)


@router.post("/{campaign_id}/experiments/{experiment_id}/retry")
def retry_experiment(campaign_id: str, experiment_id: str, db: Session = Depends(get_db)):
    campaign = db.query(Campaign).filter_by(campaign_id=campaign_id).first()
    exp = db.query(Experiment).filter_by(
        experiment_id=experiment_id,
        campaign_id=campaign.id if campaign else -1,
    ).first()
    if not campaign or not exp or exp.status != "needs_attention":
        raise HTTPException(404, "Campaign experiment needing attention not found.")
    if campaign.status != "needs_attention":
        raise HTTPException(409, "The campaign must be awaiting operator attention before retrying.")
    failed_task = db.query(Task).filter(Task.experiment_id == exp.id).order_by(Task.id.desc()).first()
    scheduler_retry = bool(exp.scheduler_error)
    if not scheduler_retry and (
        not failed_task or failed_task.status not in ("failed", "blocked", "cancelled")
    ):
        raise HTTPException(409, "No failed task or scheduler error is available to retry.")

    if scheduler_retry:
        # Scheduler failures happen before a new Task record is necessarily
        # created. current_step_index still points at the uncreated step.
        exp.retry_step_index = exp.current_step_index
    else:
        # A blocked attempt is explicitly abandoned when the operator requests a retry.
        if failed_task.status == "blocked":
            failed_task.status = "cancelled"
        db.add(TaskEvent(
            task_id=failed_task.id,
            event_type="retry_requested",
            message="Operator requested retry; a new task ID will be issued for the same workflow step.",
        ))
        exp.retry_step_index = max(0, exp.current_step_index - 1)
    exp.status = "running"
    for other in db.query(Experiment).filter_by(campaign_id=campaign.id).all():
        if other.status == "paused":
            other.status = "running"
            other.control_command = "resume"
    campaign.status = "running"
    campaign.current_experiment_id = exp.experiment_id
    db.commit()
    return serialize_campaign(campaign, db)


@router.post("/{campaign_id}/experiments/{experiment_id}/output-conflict")
def resolve_campaign_output_conflict(
    campaign_id: str,
    experiment_id: str,
    payload: "OutputConflictResolution",
    db: Session = Depends(get_db),
):
    campaign = db.query(Campaign).filter_by(campaign_id=campaign_id).first()
    exp = db.query(Experiment).filter_by(
        experiment_id=experiment_id,
        campaign_id=campaign.id if campaign else -1,
    ).first()
    if not campaign or not exp or campaign.status != "needs_attention" or exp.status != "needs_attention":
        raise HTTPException(409, "The campaign is not waiting for this experiment's output-conflict decision.")
    try:
        task = resolve_output_conflict(db, exp, payload.decision)
    except (ValueError, OSError, FileExistsError) as exc:
        db.rollback()
        raise HTTPException(409, str(exc))

    if payload.decision == "replace":
        campaign.status = "running"
        campaign.current_experiment_id = exp.experiment_id
    else:
        # Stopping only this experiment leaves the rest of the campaign eligible
        # to proceed. The experiment remains recoverable by reopening the campaign.
        exp.status = "stopped"
        exp.retry_step_index = max(0, exp.current_step_index - 1)
        db.flush()
        remaining_attention = (
            db.query(Experiment)
            .filter(Experiment.campaign_id == campaign.id, Experiment.status == "needs_attention")
            .first()
        )
        if remaining_attention is not None:
            campaign.status = "needs_attention"
            campaign.current_experiment_id = remaining_attention.experiment_id
        else:
            unfinished = db.query(Experiment).filter(
                Experiment.campaign_id == campaign.id,
                Experiment.status.notin_(["completed", "skipped", "stopped", "aborted"]),
            ).first()
            if unfinished is None:
                campaign.status = "completed"
                campaign.current_experiment_id = None
            else:
                campaign.status = "running"
                _set_campaign_pointer(db, campaign)

    db.commit()
    return serialize_campaign(campaign, db)


@router.post("/{campaign_id}/experiments/{experiment_id}/reopen")
def reopen_campaign_experiment(campaign_id: str, experiment_id: str, db: Session = Depends(get_db)):
    campaign = db.query(Campaign).filter_by(campaign_id=campaign_id).first()
    exp = db.query(Experiment).filter_by(
        experiment_id=experiment_id,
        campaign_id=campaign.id if campaign else -1,
    ).first()
    if not campaign or not exp or exp.status not in ("stopped", "aborted"):
        raise HTTPException(404, "Stopped campaign experiment not found.")
    if campaign.status == "stopped":
        raise HTTPException(409, "Reopen the parent campaign before reopening an individual experiment.")
    if campaign.status == "completed":
        campaign.status = "paused"
    exp.status = "paused" if campaign.status == "paused" else "running"
    exp.control_command = "resume" if exp.status == "running" else "pause"
    # Do not rewind current_step_index here. If the last issued task is still
    # active, the scheduler waits for it; if it completed, the next step follows.
    # A retry index is set only by an explicit Retry action or output-conflict Stop.
    if campaign.status == "needs_attention":
        # Keep the other operator decision visible; this experiment will resume
        # once that decision is resolved.
        exp.status = "paused"
    _set_campaign_pointer(db, campaign)
    db.commit()
    return serialize_campaign(campaign, db)


@router.post("/{campaign_id}/experiments/{experiment_id}/skip")
def skip_experiment(campaign_id: str, experiment_id: str, db: Session = Depends(get_db)):
    campaign = db.query(Campaign).filter_by(campaign_id=campaign_id).first()
    exp = db.query(Experiment).filter_by(
        experiment_id=experiment_id,
        campaign_id=campaign.id if campaign else -1,
    ).first()
    if not campaign or not exp or exp.status != "needs_attention":
        raise HTTPException(404, "Campaign experiment needing attention not found.")
    if campaign.status != "needs_attention":
        raise HTTPException(409, "The campaign must be awaiting operator attention before skipping.")
    failed_task = db.query(Task).filter(Task.experiment_id == exp.id).order_by(Task.id.desc()).first()
    if failed_task:
        if failed_task.status == "blocked":
            failed_task.status = "cancelled"
        db.add(TaskEvent(
            task_id=failed_task.id,
            event_type="experiment_skipped",
            message="Operator chose to skip this experiment and continue the campaign.",
        ))
    exp.status = "skipped"

    remaining_failure = (
        db.query(Experiment)
        .filter(Experiment.campaign_id == campaign.id, Experiment.status == "needs_attention")
        .first()
    )
    if remaining_failure is not None:
        campaign.status = "needs_attention"
        campaign.current_experiment_id = remaining_failure.experiment_id
    else:
        for other in db.query(Experiment).filter_by(campaign_id=campaign.id).all():
            if other.status == "paused":
                other.status = "running"
                other.control_command = "resume"
        unfinished = db.query(Experiment).filter(
            Experiment.campaign_id == campaign.id,
            Experiment.status.notin_(["completed", "skipped", "stopped", "aborted"]),
        ).first()
        if unfinished is None:
            campaign.status = "completed"
            campaign.current_experiment_id = None
        else:
            campaign.status = "running"
            _set_campaign_pointer(db, campaign)
    db.commit()
    return serialize_campaign(campaign, db)


@router.get("/{campaign_id}/experiments")
def campaign_experiments(campaign_id: str, offset: int = 0, limit: int = 10, db: Session = Depends(get_db)):
    campaign = db.query(Campaign).filter_by(campaign_id=campaign_id).first()
    if not campaign: raise HTTPException(404, "Campaign not found.")
    query = db.query(Experiment).filter(Experiment.campaign_id == campaign.id).order_by(Experiment.campaign_order)
    limit = max(1, min(limit, 100))
    offset = max(0, offset)
    items = query.offset(offset).limit(limit).all()
    return {"total": query.count(), "offset": offset, "limit": limit,
            "experiments": [{"experiment_id": e.experiment_id, "source_experiment_id": e.source_experiment_id,
                             "name": e.name, "status": e.status, "campaign_order": e.campaign_order}
                            for e in items]}

@router.get("/{campaign_id}/experiments/{experiment_id}")
def get_campaign_experiment(campaign_id: str, experiment_id: str, db: Session = Depends(get_db)):
    campaign = db.query(Campaign).filter_by(campaign_id=campaign_id).first()
    exp = db.query(Experiment).filter_by(experiment_id=experiment_id, campaign_id=campaign.id if campaign else -1).first()
    if not campaign or not exp: raise HTTPException(404, "Campaign experiment not found.")
    return _experiment_payload(exp, db)
