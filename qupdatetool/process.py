"""
Stopping and relaunching the parent application.

Getting this right is most of what separates a working updater from one that
corrupts an install. The sequence is always: ask politely, wait, escalate,
confirm the file locks are gone, install, then relaunch. Skipping the "wait
until the executable is actually unlocked" step is the classic Windows bug
where the installer fails because the old binary is still mapped.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from .config import validate_unit_name
from .errors import ProcessError

try:
    import psutil
except ImportError:  # pragma: no cover - psutil is a hard dependency
    psutil = None

#: AllowSetForegroundWindow's "any process": lets the relaunched app take focus.
ASFW_ANY = -1

#: The relaunch handoff file is always named this, inside a folder starting
#: with HANDOFF_PREFIX. The elevated copy refuses any other path.
HANDOFF_NAME = "relaunch"
HANDOFF_PREFIX = "qupdate-relaunch-"

#: How often the user-level copy looks for the elevated copy's decision (seconds).
HANDOFF_POLL_SECONDS = 0.25


def find_processes(pid: int = 0, names: tuple = (), executable: str = "") -> list:
    """
    Find the processes belonging to the parent application.

    Three signals are combined because none is reliable alone: the PID the
    parent handed us (exact, but the parent may have restarted), the process
    name (catches sibling instances), and the executable path (catches a
    renamed binary). The updater must never match itself, so its own PID and
    the whole process tree above it are excluded.
    """
    if psutil is None:
        raise ProcessError("psutil is not installed")

    own_pid = os.getpid()
    matches = {}

    wanted_names = {name.lower() for name in names if name}
    for name in list(wanted_names):
        # Match "App" and "App.exe" interchangeably.
        if name.endswith(".exe"):
            wanted_names.add(name[:-4])
        else:
            wanted_names.add(f"{name}.exe")

    wanted_exe = str(Path(executable).resolve()).lower() if executable else ""

    for process in psutil.process_iter(["pid", "name", "exe"]):
        try:
            info = process.info
            process_pid = info.get("pid")

            if process_pid in (own_pid, 0):
                continue

            process_name = (info.get("name") or "").lower()
            process_exe = (info.get("exe") or "")

            matched = False
            if (pid and process_pid == pid) or (wanted_names and process_name in wanted_names):
                matched = True
            elif wanted_exe and process_exe:
                try:
                    if str(Path(process_exe).resolve()).lower() == wanted_exe:
                        matched = True
                except (OSError, ValueError):
                    pass

            if matched:
                matches[process_pid] = process

        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

    return list(matches.values())


def stop_processes(processes: list, timeout: int = 30, force: bool = True,
                   log=None) -> list:
    """
    Terminate the given processes, escalating to a kill if they do not exit.

    Returns the list of processes that were still alive at the end, which the
    caller treats as a hard failure: installing over a running application is
    how you get a half-updated install.
    """
    if not processes:
        return []

    def note(message):
        if log:
            log(message)

    for process in processes:
        try:
            note(f"Asking {process.name()} (pid {process.pid}) to exit")
            process.terminate()
        except psutil.NoSuchProcess:
            continue
        except psutil.AccessDenied as exc:
            raise ProcessError(
                f"Not permitted to stop pid {process.pid}",
                "The updater may need to run with the same privileges as the "
                f"application: {exc}",
            ) from exc

    gone, alive = psutil.wait_procs(processes, timeout=timeout)

    for process in gone:
        note(f"pid {process.pid} exited")

    if alive and force:
        for process in alive:
            try:
                note(f"pid {process.pid} did not exit; killing it")
                process.kill()
            except psutil.NoSuchProcess:
                continue
            except psutil.AccessDenied:
                continue

        _, alive = psutil.wait_procs(alive, timeout=10)

    return alive


def wait_for_unlock(path: str | os.PathLike, timeout: int = 30, log=None) -> bool:
    """
    Wait until a file can be opened for writing.

    On Windows a terminated process can hold its image locked briefly after
    it disappears from the process list. Installing during that window fails
    in confusing ways, so the updater waits for the lock to clear rather than
    trusting that process exit means the file is free.
    """
    target = Path(path)
    if not target.exists():
        return True

    deadline = time.monotonic() + timeout
    reported = False

    while time.monotonic() < deadline:
        try:
            with open(target, "ab"):
                return True
        except PermissionError:
            if not reported and log:
                log(f"Waiting for {target.name} to be released")
                reported = True
            time.sleep(0.5)
        except OSError:
            # Not a locking problem; nothing to wait for.
            return True

    return False


def service_mode(config) -> bool:
    """Return True when the app is managed by systemd rather than by PID."""
    return (config.get("app.service_manager") or "none").lower() == "systemd"


def run_systemctl(action: str, unit: str, timeout: int = 30, log=None) -> None:
    """
    Run `systemctl <action> <unit>` and raise ProcessError on any failure.

    The command is built as a list and never goes through a shell, and the
    unit name is validated first. --no-ask-password stops systemctl waiting
    on a polkit prompt nobody can answer in a headless session. A timeout, a
    missing systemctl, and a non-zero exit all map to ProcessError (exit 7).
    """
    unit = validate_unit_name(unit)

    systemctl = shutil.which("systemctl")
    if not systemctl:
        raise ProcessError(
            "systemctl was not found",
            f"cannot {action} {unit}; service_manager is systemd but this system has no systemctl",
        )

    command = [systemctl, "--no-ask-password", action, unit]
    if log:
        log(f"Running: {' '.join(command)}")

    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ProcessError(
            f"systemctl {action} {unit} did not finish in time",
            f"timed out after {timeout} seconds",
        ) from exc
    except OSError as exc:
        raise ProcessError(f"Could not run systemctl {action} {unit}", str(exc)) from exc

    if result.returncode != 0:
        output = ((result.stdout or "") + (result.stderr or "")).strip()
        raise ProcessError(
            f"systemctl {action} {unit} failed (exit {result.returncode})",
            output[-600:] if output else "no output",
        )


def stop_service(config, log=None) -> list:
    """Stop the configured systemd unit and return its name in a list."""
    unit = config.get("app.service_unit", "")
    timeout = int(config.get("process.stop_timeout", 30))
    run_systemctl("stop", unit, timeout=timeout, log=log)
    return [unit]


def start_service(config, log=None) -> None:
    """Start the configured systemd unit."""
    unit = config.get("app.service_unit", "")
    timeout = int(config.get("process.stop_timeout", 30))
    run_systemctl("start", unit, timeout=timeout, log=log)


def stop_parent(config, log=None) -> list:
    """
    Stop the parent application described by the configuration.

    Returns the list of process names that were stopped, so the caller can
    report accurately and decide what to relaunch.
    """
    if not config.get("process.stop_parent", True):
        return []

    if service_mode(config):
        return stop_service(config, log=log)

    pid = int(config.get("process.calling_pid", 0) or 0)
    names = tuple(config.get("app.process_names", []) or ())
    executable = config.get("app.executable", "")

    if not (pid or names or executable):
        return []

    processes = find_processes(pid=pid, names=names, executable=executable)
    if not processes:
        if log:
            log("Parent application is not running")
        return []

    stopped = []
    for process in processes:
        try:
            stopped.append(process.name())
        except psutil.Error:
            stopped.append(f"pid {process.pid}")

    timeout = int(config.get("process.stop_timeout", 30))
    force = bool(config.get("process.force_after_timeout", True))

    alive = stop_processes(processes, timeout=timeout, force=force, log=log)

    if alive:
        names_alive = ", ".join(str(process.pid) for process in alive)
        raise ProcessError(
            "Could not stop the running application",
            f"still running: {names_alive}. Close it manually and retry.",
        )

    if executable:
        wait_for_unlock(executable, timeout=timeout, log=log)

    return stopped


def relaunch(config, log=None, wait: bool = True) -> bool:
    """
    Start the parent application again after a successful update.

    The new process is fully detached so it does not die when the updater
    exits, and its working directory is set to the install directory so
    relative resource paths resolve the way they do on a normal launch.

    In the elevated copy (process.relaunch_handoff set) nothing is started
    here: the decision is written to the handoff file and the user-level copy
    that started this one reopens the app as the user (see RelaunchHandoff).
    Returns True when the app was, or is about to be, started. `wait=False`
    skips process.wait_before_relaunch.
    """
    reopen = bool(config.get("ui.reopen_app", True))
    handoff = config.get("process.relaunch_handoff", "")
    if handoff and not service_mode(config):
        if reopen:
            allow_foreground(log)
        write_handoff(handoff, reopen, log)
        return reopen

    if not config.get("process.relaunch", True):
        return False

    if service_mode(config):
        start_service(config, log=log)
        return True

    if not reopen:
        if log:
            log("Not reopening the application: turned off in the update window")
        return False

    command = list(config.get("process.relaunch_command", []) or [])

    if not command:
        executable = config.get("app.executable", "")
        if not executable:
            if log:
                log("Nothing to relaunch: no executable configured")
            return False
        command = [executable]

    command += list(config.get("process.relaunch_args", []) or [])

    target = Path(command[0])
    if not target.exists():
        # The installer may have moved the binary; this is worth reporting
        # but not worth failing the whole update over, since the update
        # itself already succeeded.
        if log:
            log(f"Cannot relaunch: {target} does not exist")
        return False

    delay = int(config.get("process.wait_before_relaunch", 2)) if wait else 0
    if delay > 0:
        time.sleep(delay)

    working_dir = config.install_dir
    kwargs = {
        "cwd": str(working_dir) if working_dir and working_dir.is_dir() else None,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }

    if sys.platform.startswith("win"):
        # DETACHED_PROCESS plus a new group means the relaunched app survives
        # the updater exiting and does not inherit its console.
        kwargs["creationflags"] = (
            subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        )
    else:
        kwargs["start_new_session"] = True

    allow_foreground(log)
    try:
        if log:
            log(f"Relaunching {' '.join(command)}")
        subprocess.Popen(command, **kwargs)
    except OSError as exc:
        raise ProcessError(f"Could not relaunch {command[0]}", str(exc)) from exc

    return True


def relaunch_if_stopped(config, log=None, wait: bool = True) -> bool:
    """
    Relaunch the application unless a copy of it is already running.

    Used by the user-level copy after an elevated install: the elevated copy
    stopped the app, so it is normally gone, but starting a second instance
    next to one the user already reopened would be worse than doing nothing.
    """
    try:
        still_running = find_processes(
            names=tuple(config.get("app.process_names", []) or ()),
            executable=config.get("app.executable", ""),
        )
        if still_running:
            if log:
                log("Not relaunching: the application is already running")
            return False
        return relaunch(config, log=log, wait=wait)
    except ProcessError as exc:
        if log:
            log(f"Could not relaunch: {exc}")
        return False


def allow_foreground(log=None) -> None:
    """
    Let the next app that opens a window take the foreground (Windows only).

    Windows only gives focus to a new window when the process asking for it
    was started by, or allowed by, the foreground process. After an elevated
    install the app is started by the user-level copy, which has no window,
    so the update window (the foreground process) allows it here first.
    """
    if not sys.platform.startswith("win"):
        return
    import ctypes

    try:
        allowed = ctypes.windll.user32.AllowSetForegroundWindow(ASFW_ANY)
    except (AttributeError, OSError) as exc:
        if log:
            log(f"Could not allow the app to take focus: {exc}")
        return
    if not allowed and log:
        log("The app may open behind other windows: this process is not in the foreground")


def check_handoff_path(path) -> Path:
    """
    Return `path` as a Path if it is a relaunch handoff file, else raise.

    The elevated copy writes to this path, so it only accepts the shape
    RelaunchHandoff creates and never an arbitrary file.
    """
    target = Path(path)
    if target.name != HANDOFF_NAME or not target.parent.name.startswith(HANDOFF_PREFIX):
        raise ProcessError("Refusing to write the relaunch handoff", f"unexpected path {target}")
    if not target.parent.is_dir() or target.parent.is_symlink():
        raise ProcessError("Refusing to write the relaunch handoff", f"{target.parent} is not a folder")
    return target


def write_handoff(path, reopen: bool, log=None) -> None:
    """
    Write the elevated copy's relaunch decision ("1" reopen, "0" leave closed).

    Written to a temporary name and renamed, so the user-level copy polling
    for it never reads a half-written file. A failure is logged, not raised:
    the update itself has already succeeded, and the user-level copy falls
    back to relaunching after this process exits.
    """
    try:
        target = check_handoff_path(path)
        partial = target.with_name(f"{HANDOFF_NAME}.{os.getpid()}.tmp")
        partial.write_text("1" if reopen else "0", encoding="ascii")
        os.replace(partial, target)
    except (OSError, ProcessError) as exc:
        if log:
            log(f"Could not hand the relaunch over: {exc}")
        return
    if log:
        log("Handed the relaunch over to the user-level updater" if reopen
            else "Not reopening the application: turned off in the update window")


def read_handoff(path) -> bool | None:
    """Return the decision in a handoff file, or None while it has not been written."""
    try:
        text = Path(path).read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError):
        return None
    if text not in ("0", "1"):
        return None
    return text == "1"


class RelaunchHandoff:
    """
    The user-level side of a relaunch handed over by an elevated copy.

    The elevated copy cannot start the app (it would run as administrator or
    root), so it writes its decision to a file and this copy, still running
    as the user, polls for it while it waits. Acting on the file at once,
    rather than when the elevated copy exits, means the app starts while
    the update window is still in the foreground and can take focus, and the
    window can close on its own instead of waiting for the user.
    """

    def __init__(self, config, log=None):
        self.config = config
        self.log = log
        self.folder = Path(tempfile.mkdtemp(prefix=HANDOFF_PREFIX))
        self.path = self.folder / HANDOFF_NAME
        #: None until the elevated copy writes its decision.
        self.decision = None

    def poll(self) -> None:
        """Act on the decision once it appears; later calls do nothing."""
        if self.decision is not None:
            return
        decision = read_handoff(self.path)
        if decision is None:
            return
        self.decision = decision
        if decision:
            # The install has already finished, so wait_before_relaunch is not needed.
            relaunch_if_stopped(self.config, log=self.log, wait=False)

    def close(self) -> None:
        """Delete the handoff folder."""
        shutil.rmtree(self.folder, ignore_errors=True)


def is_running(pid: int) -> bool:
    """Return True when a PID belongs to a live process."""
    if psutil is None or not pid:
        return False
    try:
        return psutil.pid_exists(pid) and psutil.Process(pid).is_running()
    except psutil.Error:
        return False


def send_graceful_signal(pid: int) -> bool:
    """
    Ask a process to shut down cleanly, before any terminate/kill escalation.

    On POSIX this is SIGTERM. On Windows there is no portable equivalent that
    reaches a GUI application, so this is a no-op and psutil.terminate handles
    it; the function exists so callers can express the intent uniformly.
    """
    if not pid or psutil is None:
        return False

    if sys.platform.startswith("win"):
        return False

    try:
        os.kill(pid, signal.SIGTERM)
        return True
    except (OSError, ProcessLookupError):
        return False
