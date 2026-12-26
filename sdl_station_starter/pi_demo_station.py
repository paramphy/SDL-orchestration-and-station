"""Reference implementation for a single-file, file-driven SDL Station.

Copy this file and customise MACHINE_ID, INSTRUMENT_ID, check_instrument()
and execute(). Runtime communication is through SDL-SHARED files only.
"""
from __future__ import annotations

import json
import logging
import os
import random
import socket
import threading
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# ---------------------------- Station configuration -------------------------
MACHINE_ID = "DEMO-PC"
INSTRUMENT_ID = "PI-DEMO"
SHARED_FOLDER = Path(r"\\argos.storage.uu.se\MyGroups$\Bronze\SOL_SDL\Orchestration")  # Shared root; override for a local demo.
POLL_INTERVAL_S = 2.0
HEARTBEAT_INTERVAL_S = 10.0
INSTRUMENT_CHECK_INTERVAL_S = 60.0
LOG_LEVEL = logging.INFO

_HEARTBEAT_LOCK = threading.RLock()
_HEARTBEAT_STATE = ("online", "unknown", "Not checked yet", None)

# Set to False only for a station that genuinely has no physical setup step.
REQUIRE_OPERATOR_CONFIRMATION = True

# ------------------------------- File helpers -------------------------------
def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """Write in the same directory, then replace so readers never see half JSON."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + f".{os.getpid()}.{threading.get_ident()}.tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        json.dump(payload, stream, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def read_json(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as stream:
        value = json.load(stream)
    if not isinstance(value, dict):
        raise ValueError("Instruction must contain a JSON object")
    return value


def task_id_of(task: dict[str, Any], path: Path) -> str:
    return str(task.get("task_id") or path.stem)


# ------------------------------- Operator UI --------------------------------
def instruction_targets_station(path: Path) -> bool:
    """Only this instrument may claim an instruction addressed to its instrument ID."""
    try:
        task = read_json(path)
    except (OSError, ValueError) as exc:
        logging.warning("Skipping unreadable instruction %s: %s", path.name, exc)
        return False
    return task.get("machine_id") == MACHINE_ID and task.get("instrument_id") == INSTRUMENT_ID


def operator_confirmation(task: dict[str, Any]) -> tuple[str, str | None]:
    """Show on the logged-in instrument PC desktop. Returns ready/problem/cancel."""
    try:
        import tkinter as tk
        from tkinter import simpledialog
    except Exception as exc:  # pragma: no cover - platform-specific
        raise RuntimeError(f"Tkinter is unavailable; cannot obtain operator confirmation: {exc}")

    decision: dict[str, str | None] = {"value": "cancel", "note": None}
    root = tk.Tk()
    root.title(f"SDL Station — {INSTRUMENT_ID}")
    root.attributes("-topmost", True)
    root.geometry("560x360")
    root.resizable(False, False)

    title = tk.Label(root, text="Operator confirmation required", font=("Segoe UI", 16, "bold"))
    title.pack(pady=(18, 10))
    fields = [
        ("Experiment", task.get("experiment_id", "—")),
        ("Task", task.get("task_id", "—")),
        ("Sample", task.get("sample_id", "—")),
        ("Instrument", task.get("instrument_id", INSTRUMENT_ID)),
        ("Operation", task.get("operation", "—")),
    ]
    info = tk.Frame(root)
    info.pack(fill="x", padx=24)
    for label, value in fields:
        tk.Label(info, text=f"{label}:", width=13, anchor="w", font=("Segoe UI", 10, "bold")).pack(anchor="w")
        tk.Label(info, text=str(value), anchor="w", wraplength=490).pack(anchor="w", padx=(12, 0), pady=(0, 3))

    instructions = str(task.get("operator_instructions") or
                       "Transfer and position the sample, check the instrument, then press Ready / Start.")
    tk.Label(root, text=instructions, wraplength=510, justify="left", fg="#333333").pack(fill="x", padx=24, pady=12)

    buttons = tk.Frame(root)
    buttons.pack(side="bottom", pady=18)

    def choose(value: str, note: str | None = None) -> None:
        decision["value"] = value
        decision["note"] = note
        root.destroy()

    def problem() -> None:
        note = simpledialog.askstring("Problem", "Describe the problem / reason the task is blocked:", parent=root)
        if note is None:
            return
        choose("problem", note.strip() or "Operator reported a problem")

    tk.Button(buttons, text="Ready / Start", width=16, height=2,
              command=lambda: choose("ready")).pack(side="left", padx=6)
    tk.Button(buttons, text="Problem", width=12, height=2, command=problem).pack(side="left", padx=6)
    tk.Button(buttons, text="Cancel", width=12, height=2,
              command=lambda: choose("cancel", "Cancelled by operator")).pack(side="left", padx=6)
    root.protocol("WM_DELETE_WINDOW", lambda: choose("cancel", "Popup closed by operator"))
    root.mainloop()
    return decision["value"], decision["note"]


# -------------------------- Instrument-specific hooks -----------------------
def initialise() -> None:
    logging.info("Pi demo Station initialised (no hardware required).")


def check_instrument() -> tuple[bool, str]:
    return True, "Pi demo operation is ready"


def execute(operation: str, parameters: dict[str, Any], task: dict[str, Any]) -> dict[str, Any]:
    if operation != "demo.estimate_pi":
        raise ValueError(f"Unsupported demo operation: {operation}")
    samples = int(parameters.get("samples", 1_000_000))
    if samples < 1:
        raise ValueError("samples must be a positive integer")
    rng = random.Random(parameters.get("seed"))
    inside = 0
    for _ in range(samples):
        x, y = rng.random(), rng.random()
        if x*x + y*y <= 1.0:
            inside += 1
    estimate = 4.0 * inside / samples
    return {"method": "Monte Carlo", "samples": samples,
            "points_inside_circle": inside, "pi_estimate": estimate,
            "absolute_error": abs(estimate - 3.141592653589793)}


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
    """Refresh the last known state while the operator popup or operation blocks."""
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
        required = ("operation",)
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
        result = execute(str(task["operation"]), task.get("parameters", {}), task)
        publish_status(task_id, "completed", result=result)
        publish_heartbeats("online", "ready", f"Task {task_id} completed", current_task_id=None)
    except Exception as exc:
        logging.exception("Task %s failed", task_id)
        publish_status(task_id, "failed", error=f"{type(exc).__name__}: {exc}", traceback=traceback.format_exc())
        publish_heartbeats("online", "fault", f"Task {task_id} failed: {exc}", current_task_id=None)
    # Keep .claimed as a durable record. Do not auto-run it after a crash/restart.


def main() -> None:
    logging.basicConfig(level=LOG_LEVEL, format="%(asctime)s %(levelname)s %(message)s")
    inbox = SHARED_FOLDER / "instructions" / MACHINE_ID
    inbox.mkdir(parents=True, exist_ok=True)
    initialise()
    heartbeat_stop = threading.Event()
    heartbeat_thread = threading.Thread(
        target=_heartbeat_worker,
        args=(heartbeat_stop,),
        name=f"{INSTRUMENT_ID}-heartbeat",
        daemon=True,
    )
    heartbeat_thread.start()
    last_heartbeat = 0.0
    last_check = 0.0
    instrument_state, instrument_message = "unknown", "Not checked yet"
    logging.info("Watching %s", inbox)
    try:
        while True:
            now = time.monotonic()
            if now - last_check >= INSTRUMENT_CHECK_INTERVAL_S:
                try:
                    available, instrument_message = check_instrument()
                    instrument_state = "ready" if available else "unavailable"
                except Exception as exc:
                    available, instrument_message = False, str(exc)
                    instrument_state = "fault"
                last_check = now
            if now - last_heartbeat >= HEARTBEAT_INTERVAL_S:
                publish_heartbeats("online", instrument_state, instrument_message)
                last_heartbeat = now
            tasks = sorted(inbox.glob("task-*.json"))
            target_tasks = [path for path in tasks if instruction_targets_station(path)]
            if target_tasks:
                process_instruction(target_tasks[0])
                # refresh immediately after task, then continue polling
                last_heartbeat = 0.0
            else:
                time.sleep(POLL_INTERVAL_S)
    except KeyboardInterrupt:
        logging.info("Station stopping")
    finally:
        heartbeat_stop.set()
        heartbeat_thread.join(timeout=HEARTBEAT_INTERVAL_S + 1.0)
        try:
            publish_heartbeats("offline", "offline", "Station stopped")
        finally:
            shutdown()


if __name__ == "__main__":
    main()
