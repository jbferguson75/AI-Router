"""Run Streamlit, the document watcher, and the local agent worker."""

from __future__ import annotations

import atexit
import os
import signal
import subprocess
import sys
import threading
from pathlib import Path

from file_lock import acquire_file_lock


PROJECT_DIR = Path(__file__).resolve().parent
shutdown_signal = None
shutdown_requested = threading.Event()


def request_shutdown(signum, _frame):
    global shutdown_signal
    shutdown_signal = signum
    shutdown_requested.set()


def stop_process(process, name):
    if process is None or process.poll() is not None:
        return

    print(f"Stopping {name}...")
    try:
        if os.name == "nt":
            process.send_signal(signal.CTRL_BREAK_EVENT)
        else:
            process.send_signal(signal.SIGTERM)
    except (OSError, ProcessLookupError):
        if process.poll() is not None:
            return
        process.terminate()

    try:
        process.wait(timeout=15)
    except subprocess.TimeoutExpired:
        print(f"{name} did not stop in time; forcing shutdown.")
        process.kill()
        process.wait()


def acquire_instance_lock():
    lock_file = (PROJECT_DIR / ".ai_router.lock").open("a+b")
    try:
        acquire_file_lock(lock_file, blocking=False)
    except BlockingIOError:
        lock_file.close()
        print("AI Router is already running from this project directory.")
        return None

    atexit.register(lock_file.close)
    return lock_file


def main():
    global shutdown_signal

    instance_lock = acquire_instance_lock()
    if instance_lock is None:
        return 1

    watcher_script = PROJECT_DIR / "watcher.py"
    worker_script = PROJECT_DIR / "agent_worker.py"
    app_script = PROJECT_DIR / "app.py"

    if not all(script.is_file() for script in (watcher_script, worker_script, app_script)):
        print("Could not find watcher.py, agent_worker.py, and app.py beside run_app.py.")
        return 1

    signal.signal(signal.SIGINT, request_shutdown)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, request_shutdown)
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, request_shutdown)

    watcher = None
    worker = None
    streamlit = None
    exit_code = 0

    try:
        process_group_options = (
            {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
            if os.name == "nt" else {}
        )
        watcher = subprocess.Popen(
            [sys.executable, str(watcher_script)],
            cwd=PROJECT_DIR,
            **process_group_options
        )
        print("Document watcher started.")

        worker = subprocess.Popen(
            [sys.executable, str(worker_script)],
            cwd=PROJECT_DIR,
            **process_group_options
        )
        print("Local agent worker started.")

        streamlit = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "streamlit",
                "run",
                str(app_script),
                "--server.address=127.0.0.1"
            ],
            cwd=PROJECT_DIR,
            **process_group_options
        )
        print("Streamlit app starting at http://localhost:8501")

        while not shutdown_requested.wait(0.5):
            watcher_code = watcher.poll()
            worker_code = worker.poll() if worker is not None else None
            streamlit_code = streamlit.poll()

            if watcher_code is not None:
                print(f"Document watcher exited with status {watcher_code}.")
                exit_code = watcher_code or 1
                break

            if worker_code is not None:
                print(f"Local agent worker exited with status {worker_code}.")
                worker = None

            if streamlit_code is not None:
                exit_code = streamlit_code
                break

    except OSError as exc:
        print(f"Could not start the application: {exc}")
        exit_code = 1
    finally:
        stop_process(streamlit, "Streamlit")
        stop_process(worker, "local agent worker")
        stop_process(watcher, "document watcher")

    if shutdown_signal == signal.SIGINT:
        return 130
    if shutdown_signal == getattr(signal, "SIGTERM", None):
        return 143
    if (
        shutdown_signal is not None
        and shutdown_signal == getattr(signal, "SIGBREAK", None)
    ):
        return 130
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
