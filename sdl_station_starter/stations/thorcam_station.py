"""Reference implementation for a single-file, file-driven SDL Station.

Copy this file and customise MACHINE_ID, INSTRUMENT_ID, check_instrument()
and execute(). Runtime communication is through SDL-SHARED files only.
"""
from __future__ import annotations

import json
import logging
from logging.handlers import RotatingFileHandler
import os
import random
import re
import socket
import threading
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# ---------------------------- Station configuration -------------------------
MACHINE_ID = "SULFURIZATION-PC"
INSTRUMENT_ID = "THORCAM"
# ThorCam is the designated owner of the shared SULFURIZATION-PC machine
# heartbeat. Other station processes on this PC must set this to False.
PUBLISH_MACHINE_HEARTBEAT = True
SHARED_FOLDER = Path(r"\\argos.storage.uu.se\MyGroups$\Bronze\SOL_SDL\Orchestration")
POLL_INTERVAL_S = 2.0
HEARTBEAT_INTERVAL_S = 10.0
INSTRUMENT_CHECK_INTERVAL_S = 60.0
LOG_LEVEL = logging.INFO
LOG_DIRECTORY = Path(__file__).resolve().parent / "logs"
LOG_FILE = LOG_DIRECTORY / f"{INSTRUMENT_ID.lower()}_station.log"
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUP_COUNT = 5

_HEARTBEAT_LOCK = threading.RLock()
_HEARTBEAT_STATE = ("online", "unknown", "Not checked yet", None)


def configure_logging() -> None:
    """Configure rotating file logging; safe when launched with pythonw.exe."""
    LOG_DIRECTORY.mkdir(parents=True, exist_ok=True)
    root_logger = logging.getLogger()
    root_logger.setLevel(LOG_LEVEL)
    # Avoid duplicate handlers if main() is called more than once in a test.
    if not any(getattr(handler, "_sdl_station_handler", False) for handler in root_logger.handlers):
        handler = RotatingFileHandler(
            LOG_FILE, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUP_COUNT,
            encoding="utf-8", delay=True
        )
        handler._sdl_station_handler = True
        handler.setFormatter(logging.Formatter(
            "%(asctime)s | %(levelname)s | %(name)s | %(message)s"
        ))
        root_logger.addHandler(handler)
    logging.info("=" * 72)
    logging.info("Station process starting; log file: %s", LOG_FILE)
    logging.info("Python: %s | PID: %s | Host: %s", os.sys.version.split()[0], os.getpid(), socket.gethostname())


# Set to False only for a station that genuinely has no physical setup step.
REQUIRE_OPERATOR_CONFIRMATION = True

# ------------------------------- File helpers -------------------------------
def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """Write in the same directory, then replace so readers never see half JSON."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + f".{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with temporary.open("w", encoding="utf-8") as stream:
            json.dump(payload, stream, indent=2, default=str)
            stream.flush()
            os.fsync(stream.fileno())
        # SMB shares can briefly deny replacement while another client has
        # the destination open. Retry transient PermissionError responses.
        for attempt in range(5):
            try:
                os.replace(temporary, path)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.2 * (attempt + 1))
    finally:
        # Remove a leftover temporary file if writing/replacing failed.
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            logging.warning("Could not remove temporary file %s", temporary, exc_info=True)


def read_json(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as stream:
        value = json.load(stream)
    if not isinstance(value, dict):
        raise ValueError("Instruction must contain a JSON object")
    return value


def task_id_of(task: dict[str, Any], path: Path) -> str:
    return str(task.get("task_id") or path.stem)


def instruction_targets_station(path: Path) -> bool:
    """Only this instrument may claim an instruction addressed to its instrument ID."""
    try:
        task = read_json(path)
    except (OSError, ValueError) as exc:
        logging.warning("Skipping unreadable instruction %s: %s", path.name, exc)
        return False
    return task.get("machine_id") == MACHINE_ID and task.get("instrument_id") == INSTRUMENT_ID


# ------------------------------- Operator UI --------------------------------
def operator_confirmation(task: dict[str, Any]) -> tuple[str, str | None]:
    """Show an operator confirmation window with a persistent bottom button row."""
    try:
        import tkinter as tk
        from tkinter import simpledialog
    except Exception as exc:  # pragma: no cover - platform-specific
        raise RuntimeError(
            f"Tkinter is unavailable; cannot obtain operator confirmation: {exc}"
        ) from exc

    decision: dict[str, str | None] = {"value": "cancel", "note": None}

    root = tk.Tk()
    root.title(f"SDL Station — {INSTRUMENT_ID}")
    root.attributes("-topmost", True)
    root.geometry("620x460")
    root.minsize(520, 420)
    root.resizable(True, True)

    # Use grid so the action buttons always retain their own bottom row.
    root.columnconfigure(0, weight=1)
    root.rowconfigure(2, weight=1)
    root.rowconfigure(3, minsize=82)

    title = tk.Label(
        root,
        text="Operator confirmation required",
        font=("Segoe UI", 16, "bold"),
        anchor="w",
    )
    title.grid(row=0, column=0, sticky="ew", padx=24, pady=(18, 12))

    fields = [
        ("Experiment", task.get("experiment_id", "—")),
        ("Task", task.get("task_id", "—")),
        ("Sample", task.get("sample_id", "—")),
        ("Instrument", task.get("instrument_id", INSTRUMENT_ID)),
        ("Operation", task.get("operation", "—")),
    ]

    info = tk.Frame(root)
    info.grid(row=1, column=0, sticky="ew", padx=24)
    info.columnconfigure(1, weight=1)

    for row, (label, value) in enumerate(fields):
        tk.Label(
            info,
            text=f"{label}:",
            width=13,
            anchor="w",
            font=("Segoe UI", 10, "bold"),
        ).grid(row=row, column=0, sticky="nw", pady=2)
        tk.Label(
            info,
            text=str(value),
            anchor="w",
            justify="left",
            wraplength=480,
        ).grid(row=row, column=1, sticky="ew", padx=(8, 0), pady=2)

    instructions = str(
        task.get("operator_instructions")
        or "Transfer and position the sample, check the instrument, then press Ready / Start."
    )
    instruction_label = tk.Label(
        root,
        text=instructions,
        wraplength=560,
        justify="left",
        anchor="nw",
        fg="#333333",
    )
    instruction_label.grid(
        row=2, column=0, sticky="nsew", padx=24, pady=(14, 8)
    )

    button_bar = tk.Frame(root, bd=1, relief="groove")
    button_bar.grid(
        row=3, column=0, sticky="ew", padx=16, pady=(6, 14)
    )
    button_bar.columnconfigure(0, weight=1)
    button_bar.columnconfigure(1, weight=1)
    button_bar.columnconfigure(2, weight=1)

    def choose(value: str, note: str | None = None) -> None:
        decision["value"] = value
        decision["note"] = note
        root.destroy()

    def problem() -> None:
        note = simpledialog.askstring(
            "Problem",
            "Describe the problem / reason the task is blocked:",
            parent=root,
        )
        if note is None:
            return
        choose("problem", note.strip() or "Operator reported a problem")

    ready_button = tk.Button(
        button_bar,
        text="Ready / Start",
        width=16,
        height=2,
        command=lambda: choose("ready"),
    )
    ready_button.grid(row=0, column=0, padx=8, pady=12)

    problem_button = tk.Button(
        button_bar,
        text="Problem",
        width=12,
        height=2,
        command=problem,
    )
    problem_button.grid(row=0, column=1, padx=8, pady=12)

    cancel_button = tk.Button(
        button_bar,
        text="Cancel",
        width=12,
        height=2,
        command=lambda: choose("cancel", "Cancelled by operator"),
    )
    cancel_button.grid(row=0, column=2, padx=8, pady=12)

    root.protocol(
        "WM_DELETE_WINDOW",
        lambda: choose("cancel", "Popup closed by operator"),
    )

    # Centre the window and ensure the requested layout is calculated before display.
    root.update_idletasks()
    screen_width = root.winfo_screenwidth()
    screen_height = root.winfo_screenheight()
    x = max(0, (screen_width - 620) // 2)
    y = max(0, (screen_height - 460) // 2)
    root.geometry(f"620x460+{x}+{y}")

    root.mainloop()
    return decision["value"], decision["note"]


# -------------------------- Instrument-specific hooks -----------------------
def initialise() -> None:
    logging.info("ThorCam Station starting; thorcam_api is imported only when needed.")


def check_instrument() -> tuple[bool, str]:
    """Open/close the camera for a connectivity check. This may briefly reserve it."""
    try:
        from thorcam_api import ThorCam
        with ThorCam() as camera:
            info = camera.info()
        return True, f"ThorCam available: {info}"
    except Exception as exc:
        return False, f"ThorCam check failed: {type(exc).__name__}: {exc}"


def safe_folder_name(value: str, field_name: str) -> str:
    """Return a safe single folder-name component."""
    value = str(value or "").strip()
    if not value or value in {".", ".."} or re.search(r'[<>:"/\\|?*]', value):
        raise ValueError(f"Missing or invalid {field_name}: {value!r}")
    return value


def experiment_output_paths(task: dict[str, Any]) -> tuple[Path, Path, Path]:
    """Resolve the Orchestrator-selected output destination under shared storage.

    Campaign re-imports may assign a new runtime experiment ID while deliberately
    reusing a previous run's physical output folder. The instruction destination
    is therefore authoritative; the legacy ID-based path remains a fallback.
    """
    destination = task.get("destination")
    if not destination:
        destination = (task.get("parameters") or {}).get("output_path")

    if destination:
        relative = Path(str(destination))
        if relative.is_absolute() or any(part in {"", ".", ".."} for part in relative.parts):
            raise ValueError(f"Unsafe relative task destination: {destination!r}")
        shared_root = SHARED_FOLDER.resolve()
        experiment_root = (SHARED_FOLDER / relative).resolve()
        if experiment_root == shared_root or shared_root not in experiment_root.parents:
            raise ValueError(f"Task destination escapes shared folder: {destination!r}")
    else:
        experiment_id = safe_folder_name(task.get("experiment_id"), "experiment_id")
        experiment_name = safe_folder_name(task.get("experiment_name"), "experiment_name")
        experiment_root = SHARED_FOLDER / "data" / experiment_id / f"{experiment_id}_{experiment_name}"

    # Do not create the directory until an RGB frame has been captured.
    return experiment_root, experiment_root, experiment_root


def execute(operation: str, parameters: dict[str, Any], task: dict[str, Any]) -> dict[str, Any]:
    """Supported operations: camera.check and camera.capture (RGB PNG)."""
    if operation == "camera.check":
        available, message = check_instrument()
        if not available:
            raise RuntimeError(message)
        return {"available": True, "message": message}

    if operation != "camera.capture":
        raise ValueError(f"Unsupported ThorCam operation: {operation}")

    try:
        import numpy as np
        from PIL import Image
    except ImportError as exc:
        raise RuntimeError(
            "RGB PNG saving requires numpy and Pillow. Install them with: "
            "python -m pip install numpy pillow"
        ) from exc

    from thorcam_api import ThorCam

    experiment_root, data_dir, metadata_dir = experiment_output_paths(task)
    experiment_id = safe_folder_name(task.get("experiment_id"), "experiment_id")
    experiment_name = safe_folder_name(task.get("experiment_name"), "experiment_name")
    task_id = safe_folder_name(task_id_of(task, Path("camera-capture")), "task_id")
    # File names identify the experiment/type, not the individual task.
    image_path = data_dir / f"{experiment_id}_{experiment_name}.png"
    metadata_path = metadata_dir / f"{experiment_id}_{experiment_name}_metadata.json"

    exposure_ms = float(parameters.get("exposure_ms", 10.0))
    gain = parameters.get("gain", 0)
    if exposure_ms <= 0:
        raise ValueError("exposure_ms must be greater than zero")

    with ThorCam(poll_timeout_ms=10000) as camera:
        camera.set_parameters(exposure_ms=exposure_ms, gain=gain)
        camera_info = camera.info()
        acquisition_time = datetime.now().astimezone().isoformat()
        rgb_frame = camera.capture_rgb(timeout_s=10.0)

    image = np.asarray(rgb_frame)
    if image.ndim == 3 and image.shape[0] in (3, 4) and image.shape[-1] not in (3, 4):
        image = np.moveaxis(image, 0, -1)
    if image.ndim != 3 or image.shape[-1] not in (3, 4):
        raise ValueError(
            "capture_rgb() did not return an RGB/RGBA image. "
            f"Received array with shape {image.shape} and dtype {image.dtype}."
        )
    if image.dtype != np.uint8:
        image = np.clip(image, 0, 255).astype(np.uint8)
    # Create the folder only after capture succeeds. Empty folders left by
    # interrupted file writes are ignored by the orchestrator on retry.
    data_dir.mkdir(parents=True, exist_ok=True)
    # Write to a temporary PNG first so an interrupted write cannot leave a
    # partially written final image. Replace is atomic on the same filesystem.
    temporary_image = image_path.with_name(image_path.stem + f".{os.getpid()}.{threading.get_ident()}.tmp.png")
    try:
        Image.fromarray(image).save(temporary_image, format="PNG")
        os.replace(temporary_image, image_path)
    finally:
        temporary_image.unlink(missing_ok=True)
    logging.info("Saved RGB image: %s | shape=%s | dtype=%s", image_path, image.shape, image.dtype)

    metadata = {
        "experiment_id": task.get("experiment_id"),
        "experiment_name": task.get("experiment_name"),
        "experiment_folder": str(experiment_root),
        "task_id": task_id,
        "sample_id": task.get("sample_id"),
        "instrument_id": INSTRUMENT_ID,
        "machine_id": MACHINE_ID,
        "acquisition_timestamp": acquisition_time,
        "operation": operation,
        "camera": camera_info,
        "requested_settings": {"exposure_ms": exposure_ms, "gain": gain},
        "image": {
            "filename": image_path.name,
            "relative_path": image_path.name,
            "format": "PNG",
            "mode": "RGB" if image.shape[-1] == 3 else "RGBA",
            "shape": [int(value) for value in image.shape],
            "dtype": str(image.dtype),
            "bits_per_channel": 8,
        },
    }
    atomic_write_json(metadata_path, metadata)
    logging.info("Saved instrument metadata: %s", metadata_path)

    return {
        "experiment_directory": str(experiment_root),
        "image_path": str(image_path),
        "metadata_path": str(metadata_path),
        "image_mode": metadata["image"]["mode"],
        "shape": metadata["image"]["shape"],
        "dtype": str(image.dtype),
        "exposure_ms": exposure_ms,
        "gain": gain,
    }


def shutdown() -> None:
    """Close hardware connections / release resources here."""
    pass


# ------------------------------- Station loop -------------------------------
def publish_status(task_id: str, status: str, **extra: Any) -> None:
    payload = {"machine_id": MACHINE_ID, "instrument_id": INSTRUMENT_ID,
               "task_id": task_id, "status": status, "updated_at": utc_now(), **extra}
    atomic_write_json(SHARED_FOLDER / "status" / MACHINE_ID / f"{task_id}.json", payload)


def _write_heartbeat_files(machine_state: str, instrument_state: str, message: str, current_task_id: str | None = None) -> None:
    timestamp = utc_now()
    if PUBLISH_MACHINE_HEARTBEAT:
        atomic_write_json(SHARED_FOLDER / "heartbeat" / "machines" / f"{MACHINE_ID}.json", {
            "machine_id": MACHINE_ID, "hostname": socket.gethostname(), "state": machine_state,
            "updated_at": timestamp, "message": message,
        })
    atomic_write_json(SHARED_FOLDER / "heartbeat" / "instruments" / f"{INSTRUMENT_ID}.json", {
        "machine_id": MACHINE_ID, "instrument_id": INSTRUMENT_ID,
        "state": instrument_state, "updated_at": timestamp, "message": message, "current_task_id": current_task_id,
    })


def publish_heartbeats(machine_state: str, instrument_state: str, message: str = "", current_task_id: str | None = None) -> None:
    global _HEARTBEAT_STATE
    with _HEARTBEAT_LOCK:
        _HEARTBEAT_STATE = (machine_state, instrument_state, message, current_task_id)
        _write_heartbeat_files(*_HEARTBEAT_STATE)


def _heartbeat_worker(stop_event: threading.Event) -> None:
    """Refresh the last known state while operator and camera calls block."""
    while not stop_event.wait(HEARTBEAT_INTERVAL_S):
        try:
            with _HEARTBEAT_LOCK:
                _write_heartbeat_files(*_HEARTBEAT_STATE)
        except Exception:
            logging.exception("Could not refresh station heartbeat")


def process_instruction(instruction_path: Path) -> None:
    # Atomic rename in the SAME folder prevents two Station instances claiming one task.
    claimed_path = instruction_path.with_name(instruction_path.name + ".claimed")
    task_id_hint = instruction_path.stem
    # Publish task ownership before the atomic rename. Recovery code can then
    # distinguish an idle restarted station from one claiming this instruction.
    publish_heartbeats(
        "online",
        "waiting_for_operator",
        f"Claiming task {task_id_hint}",
        current_task_id=task_id_hint,
    )
    try:
        os.replace(instruction_path, claimed_path)
    except FileNotFoundError:
        # Another station instance may have won the rename. Keep its task
        # identity when the claimed file exists; clear only if no claim exists.
        if not claimed_path.exists():
            publish_heartbeats("online", "ready", "No task claimed", current_task_id=None)
        return

    task: dict[str, Any] = {}
    task_id = claimed_path.stem.removesuffix(".json")
    try:
        task = read_json(claimed_path)
        task_id = task_id_of(task, claimed_path)
        logging.info("Claimed task %s from %s", task_id, instruction_path.name)
        required = ("operation", "experiment_id", "experiment_name")
        missing = [key for key in required if not task.get(key)]
        if missing:
            raise ValueError(f"Missing required instruction field(s): {', '.join(missing)}")
        if task.get("machine_id") != MACHINE_ID:
            raise ValueError(f"Instruction targets {task.get('machine_id')}, not {MACHINE_ID}")
        if task.get("instrument_id") != INSTRUMENT_ID:
            raise ValueError(f"Instruction targets {task.get('instrument_id')}, not {INSTRUMENT_ID}")

        # Do not ask the operator to prepare a sample if the instrument is known
        # to be unavailable. The task remains claimed and is marked blocked for
        # explicit Orchestrator/operator recovery.
        available, instrument_message = check_instrument()
        if not available:
            publish_status(task_id, "blocked", message=f"Instrument unavailable: {instrument_message}")
            publish_heartbeats("online", "unavailable", instrument_message)
            return

        publish_status(task_id, "waiting_for_operator", instruction_file=claimed_path.name)
        publish_heartbeats("online", "waiting_for_operator", f"Waiting for task {task_id}", current_task_id=task_id)
        if REQUIRE_OPERATOR_CONFIRMATION:
            decision, note = operator_confirmation(task)
            if decision == "problem":
                publish_status(task_id, "blocked", message=note or "Operator reported a problem")
                publish_heartbeats("online", "fault", note or "Operator reported a problem")
                return
            if decision != "ready":
                publish_status(task_id, "cancelled", message=note or "Cancelled by operator")
                publish_heartbeats("online", "ready", "Task cancelled by operator")
                return

        publish_status(task_id, "running")
        publish_heartbeats("busy", "busy", f"Executing task {task_id}", current_task_id=task_id)
        logging.info("Executing task %s operation=%s", task_id, task["operation"])
        result = execute(str(task["operation"]), task.get("parameters", {}), task)
        logging.info("Task %s operation returned successfully", task_id)
        publish_status(task_id, "completed", result=result)
        publish_heartbeats("online", "ready", f"Task {task_id} completed", current_task_id=None)
    except Exception as exc:
        logging.exception("Task %s failed", task_id)
        try:
            publish_status(task_id, "failed", error=f"{type(exc).__name__}: {exc}", traceback=traceback.format_exc())
        except Exception:
            logging.exception("Could not publish failed status for task %s", task_id)
        try:
            publish_heartbeats("online", "fault", f"Task {task_id} failed: {exc}", current_task_id=None)
        except Exception:
            logging.exception("Could not publish fault heartbeat for task %s", task_id)
    # Keep .claimed as a durable record. Do not auto-run it after a crash/restart.


def main() -> None:
    configure_logging()
    inbox = SHARED_FOLDER / "instructions" / MACHINE_ID
    last_heartbeat = 0.0
    last_check = 0.0
    instrument_state, instrument_message = "unknown", "Not checked yet"
    stopping_reason = "Station stopped"

    try:
        inbox.mkdir(parents=True, exist_ok=True)
        logging.info("Configuration: machine=%s instrument=%s shared_folder=%s", MACHINE_ID, INSTRUMENT_ID, SHARED_FOLDER)
        initialise()
        logging.info("Station initialised; watching instruction folder %s", inbox)
        heartbeat_stop = threading.Event()
        heartbeat_thread = threading.Thread(
            target=_heartbeat_worker,
            args=(heartbeat_stop,),
            name=f"{INSTRUMENT_ID}-heartbeat",
            daemon=True,
        )
        heartbeat_thread.start()

        while True:
            now = time.monotonic()

            if now - last_check >= INSTRUMENT_CHECK_INTERVAL_S:
                try:
                    available, instrument_message = check_instrument()
                    instrument_state = "ready" if available else "unavailable"
                    logging.info("Instrument check: state=%s message=%s", instrument_state, instrument_message)
                except Exception as exc:
                    instrument_message = f"{type(exc).__name__}: {exc}"
                    instrument_state = "fault"
                    logging.exception("Instrument health check failed")
                last_check = now

            if now - last_heartbeat >= HEARTBEAT_INTERVAL_S:
                try:
                    publish_heartbeats("online", instrument_state, instrument_message)
                    last_heartbeat = now
                except Exception:
                    # Shared-folder outages should be logged, not silently kill the process.
                    logging.exception("Could not publish heartbeat; will retry")
                    last_heartbeat = now - HEARTBEAT_INTERVAL_S + min(5.0, HEARTBEAT_INTERVAL_S)

            try:
                tasks = sorted(inbox.glob("task-*.json"))
            except OSError:
                logging.exception("Could not scan instruction folder %s", inbox)
                time.sleep(max(POLL_INTERVAL_S, 5.0))
                continue

            target_tasks = [path for path in tasks if instruction_targets_station(path)]
            if target_tasks:
                instruction_path = target_tasks[0]
                logging.info("Found instruction for %s: %s", INSTRUMENT_ID, instruction_path.name)
                try:
                    process_instruction(instruction_path)
                except Exception:
                    # Last-resort guard: a status/heartbeat write failure must not terminate the station.
                    logging.exception("Unhandled error while processing %s; claimed task will not be auto-retried", instruction_path)
                last_heartbeat = 0.0
            else:
                time.sleep(POLL_INTERVAL_S)

    except KeyboardInterrupt:
        stopping_reason = "Stopped by keyboard interrupt"
        logging.info(stopping_reason)
    except Exception:
        stopping_reason = "Station terminated after an unrecoverable startup/runtime error"
        logging.exception(stopping_reason)
        raise
    finally:
        logging.info("Station shutdown started")
        if "heartbeat_stop" in locals():
            heartbeat_stop.set()
            heartbeat_thread.join(timeout=HEARTBEAT_INTERVAL_S + 1.0)
        try:
            publish_heartbeats("offline", "offline", stopping_reason)
        except Exception:
            logging.exception("Could not publish final offline heartbeat")
        try:
            shutdown()
        except Exception:
            logging.exception("Error during instrument shutdown")
        logging.info("Station shutdown finished")


if __name__ == "__main__":
    main()
