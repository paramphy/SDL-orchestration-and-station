"""Single-file, file-driven SDL Station template.

Copy this file for an instrument Station. Runtime communication is through
SDL-SHARED files only. Implement initialise(), check_instrument(), execute()
and shutdown() for the instrument. Only add hardware parameters that the instrument requires.
"""
from __future__ import annotations

import json
import logging
from logging.handlers import RotatingFileHandler
import os
import re
import socket
import threading
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# ---------------------------- Station configuration -------------------------
MACHINE_ID = "CHANGE-ME-PC"
INSTRUMENT_ID = "CHANGE-ME-INSTRUMENT"
# Set True for exactly one station process per physical machine. Other
# instruments on the same PC should publish only their instrument heartbeat.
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

REQUIRE_OPERATOR_CONFIRMATION = True


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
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


def safe_folder_name(value: str, field_name: str) -> str:
    value = str(value or "").strip()
    if not value or value in {".", ".."} or re.search(r'[<>:"/\\|?*]', value):
        raise ValueError(f"Missing or invalid {field_name}: {value!r}")
    return value


def experiment_output_paths(task: dict[str, Any]) -> tuple[Path, Path, Path]:
    """Resolve the orchestrator-selected output destination under the shared root.

    The destination is authoritative for campaign reruns: the runtime experiment
    ID can be new while the operator deliberately reuses a previous data folder.
    """
    destination = task.get("destination")
    if not destination:
        parameters = task.get("parameters") or {}
        destination = parameters.get("output_path")

    if destination:
        relative = Path(str(destination))
        if relative.is_absolute() or any(part in {"", ".", ".."} for part in relative.parts):
            raise ValueError(f"Unsafe relative task destination: {destination!r}")
        shared_root = SHARED_FOLDER.resolve()
        experiment_root = (SHARED_FOLDER / relative).resolve()
        if experiment_root == shared_root or shared_root not in experiment_root.parents:
            raise ValueError(f"Task destination escapes shared folder: {destination!r}")
    else:
        # Backward-compatible fallback for older instructions without destination.
        experiment_id = safe_folder_name(task.get("experiment_id"), "experiment_id")
        experiment_name = safe_folder_name(task.get("experiment_name"), "experiment_name")
        experiment_root = SHARED_FOLDER / "data" / experiment_id / f"{experiment_id}_{experiment_name}"

    experiment_root.mkdir(parents=True, exist_ok=True)
    # Return the same directory for data and metadata: no nested folders.
    return experiment_root, experiment_root, experiment_root


# ------------------------------- Operator UI --------------------------------
def operator_confirmation(task: dict[str, Any]) -> tuple[str, str | None]:
    """Operator must prepare/transfer the sample before authorising execution."""
    try:
        import tkinter as tk
        from tkinter import simpledialog
    except Exception as exc:
        raise RuntimeError(f"Tkinter is unavailable: {exc}") from exc

    decision: dict[str, str | None] = {"value": "cancel", "note": None}
    root = tk.Tk()
    root.title(f"SDL Station — {INSTRUMENT_ID}")
    root.attributes("-topmost", True)
    root.geometry("620x460")
    root.minsize(520, 420)
    root.resizable(True, True)
    root.columnconfigure(0, weight=1)
    root.rowconfigure(2, weight=1)
    root.rowconfigure(3, minsize=82)

    tk.Label(root, text="Operator confirmation required", font=("Segoe UI", 16, "bold"), anchor="w").grid(
        row=0, column=0, sticky="ew", padx=24, pady=(18, 12))
    info = tk.Frame(root)
    info.grid(row=1, column=0, sticky="ew", padx=24)
    info.columnconfigure(1, weight=1)
    fields = [("Experiment", task.get("experiment_id", "—")),
              ("Experiment name", task.get("experiment_name", "—")),
              ("Task", task.get("task_id", "—")),
              ("Sample", task.get("sample_id", "—")),
              ("Instrument", task.get("instrument_id", INSTRUMENT_ID)),
              ("Operation", task.get("operation", "—"))]
    for row, (label, value) in enumerate(fields):
        tk.Label(info, text=f"{label}:", width=15, anchor="w", font=("Segoe UI", 10, "bold")).grid(
            row=row, column=0, sticky="nw", pady=2)
        tk.Label(info, text=str(value), anchor="w", justify="left", wraplength=460).grid(
            row=row, column=1, sticky="ew", padx=(8, 0), pady=2)
    instructions = str(task.get("operator_instructions") or
                       "Transfer and position the sample, check the instrument, then press Ready / Start.")
    tk.Label(root, text=instructions, wraplength=560, justify="left", anchor="nw").grid(
        row=2, column=0, sticky="nsew", padx=24, pady=(14, 8))
    buttons = tk.Frame(root, bd=1, relief="groove")
    buttons.grid(row=3, column=0, sticky="ew", padx=16, pady=(6, 14))
    for column in range(3):
        buttons.columnconfigure(column, weight=1)

    def choose(value: str, note: str | None = None) -> None:
        decision["value"], decision["note"] = value, note
        root.destroy()

    def problem() -> None:
        note = simpledialog.askstring("Problem", "Describe the problem / reason the task is blocked:", parent=root)
        if note is not None:
            choose("problem", note.strip() or "Operator reported a problem")

    tk.Button(buttons, text="Ready / Start", width=16, height=2, command=lambda: choose("ready")).grid(
        row=0, column=0, padx=8, pady=12)
    tk.Button(buttons, text="Problem", width=12, height=2, command=problem).grid(
        row=0, column=1, padx=8, pady=12)
    tk.Button(buttons, text="Cancel", width=12, height=2,
              command=lambda: choose("cancel", "Cancelled by operator")).grid(row=0, column=2, padx=8, pady=12)
    root.protocol("WM_DELETE_WINDOW", lambda: choose("cancel", "Popup closed by operator"))
    root.update_idletasks()
    x = max(0, (root.winfo_screenwidth() - 620) // 2)
    y = max(0, (root.winfo_screenheight() - 460) // 2)
    root.geometry(f"620x460+{x}+{y}")
    root.mainloop()
    return decision["value"], decision["note"]


# -------------------------- Instrument-specific hooks -----------------------
def initialise() -> None:
    """Initialise local instrument software/hardware."""
    pass


def check_instrument() -> tuple[bool, str]:
    """Return (available, message). Replace with the instrument connectivity check."""
    return True, "Instrument check not implemented; template placeholder"


def execute(operation: str, parameters: dict[str, Any], task: dict[str, Any]) -> dict[str, Any]:
    """Implement instrument operations here. Use experiment_output_paths(task)."""
    raise ValueError(f"Unsupported operation in template: {operation}")


def shutdown() -> None:
    """Release instrument resources."""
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
            "updated_at": timestamp, "message": message})
    atomic_write_json(SHARED_FOLDER / "heartbeat" / "instruments" / f"{INSTRUMENT_ID}.json", {
        "machine_id": MACHINE_ID, "instrument_id": INSTRUMENT_ID,
        "state": instrument_state, "updated_at": timestamp, "message": message, "current_task_id": current_task_id})


def publish_heartbeats(machine_state: str, instrument_state: str, message: str = "", current_task_id: str | None = None) -> None:
    global _HEARTBEAT_STATE
    with _HEARTBEAT_LOCK:
        _HEARTBEAT_STATE = (machine_state, instrument_state, message, current_task_id)
        _write_heartbeat_files(*_HEARTBEAT_STATE)


def _heartbeat_worker(stop_event: threading.Event) -> None:
    """Refresh the last known state while operator and instrument calls block."""
    while not stop_event.wait(HEARTBEAT_INTERVAL_S):
        try:
            with _HEARTBEAT_LOCK:
                _write_heartbeat_files(*_HEARTBEAT_STATE)
        except Exception:
            logging.exception("Could not refresh station heartbeat")


def process_instruction(instruction_path: Path) -> None:
    claimed_path = instruction_path.with_name(instruction_path.name + ".claimed")
    task_id_hint = instruction_path.stem
    # Publish ownership before the atomic rename so recovery can distinguish
    # an idle restarted station from one that is currently claiming this task.
    publish_heartbeats(
        "online",
        "waiting_for_operator",
        f"Claiming task {task_id_hint}",
        current_task_id=task_id_hint,
    )
    try:
        os.replace(instruction_path, claimed_path)
    except FileNotFoundError:
        if not claimed_path.exists():
            publish_heartbeats("online", "ready", "No task claimed", current_task_id=None)
        return
    task: dict[str, Any] = {}
    task_id = claimed_path.stem.removesuffix(".json")
    try:
        task = read_json(claimed_path)
        task_id = task_id_of(task, claimed_path)
        logging.info("Claimed task %s from %s", task_id, instruction_path.name)
        for key in ("operation", "experiment_id", "experiment_name"):
            if not task.get(key):
                raise ValueError(f"Missing required instruction field: {key}")
        if task.get("machine_id") != MACHINE_ID:
            raise ValueError(f"Instruction targets {task.get('machine_id')}, not {MACHINE_ID}")
        if task.get("instrument_id") != INSTRUMENT_ID:
            raise ValueError(f"Instruction targets {task.get('instrument_id')}, not {INSTRUMENT_ID}")
        available, message = check_instrument()
        if not available:
            publish_status(task_id, "blocked", message=f"Instrument unavailable: {message}")
            publish_heartbeats("online", "unavailable", message)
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
