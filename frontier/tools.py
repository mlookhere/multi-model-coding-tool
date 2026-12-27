"""Low-cost deterministic tools, bounded diagnostics and automation economics."""
from dataclasses import dataclass
import math
import json
import os
import signal
from pathlib import Path
import subprocess
import time
from uuid import uuid4

from .config import Blocked


@dataclass(frozen=True)
class CommandResult:
    code: int
    stdout: Path
    stderr: Path
    seconds: float


def _command_state(path, **record):
    """Persist launch state without prompt, environment or command arguments."""
    temp = path.with_name(path.name + "." + uuid4().hex + ".tmp")
    try:
        with temp.open("x", encoding="utf-8") as stream:
            json.dump(record, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _group_alive(pid):
    """Check only the newly created POSIX process group, never arbitrary PIDs."""
    try:
        os.killpg(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def run_command(argv: list[str], root: Path, logs: Path, name: str,
                timeout: int, prompt: str | None = None) -> CommandResult:
    stdout, stderr = logs / f"{name}.out", logs / f"{name}.err"
    journal = logs / f"{name}.process.json"
    started = time.monotonic()
    record = {"status": "launching", "platform": os.name, "pid": None,
              "started_at": time.time(), "containment": "posix-group" if os.name != "nt" else "best-effort"}
    proc = None
    _command_state(journal, **record)
    try:
        with stdout.open("wb") as out, stderr.open("wb") as err:
            proc = subprocess.Popen(argv, cwd=root, stdin=subprocess.PIPE,
                                    stdout=out, stderr=err, start_new_session=os.name != "nt")
            record.update(status="running", pid=proc.pid)
            _command_state(journal, **record)
            proc.communicate(prompt.encode() if prompt is not None else b"", timeout=timeout)
            # A successful parent exit is not sufficient when a child in its
            # process group remains. Block acceptance even after best-effort kill.
            if os.name != "nt" and _group_alive(proc.pid):
                raise Blocked(f"{name} left surviving process-group members; inspect logs: {logs}")
            record.update(status="exited", code=proc.returncode, finished_at=time.time())
            _command_state(journal, **record)
    except BaseException as exc:
        # Any unexpected failure after spawning is treated as uncertain, not
        # simply timeout. Keep the journal even if termination or logging fails.
        if proc is not None:
            record.update(status="interrupted", pid=proc.pid)
            try:
                _command_state(journal, **record)
            finally:
                terminate_tree(proc)
        else:
            # A failure during process creation is not proof that no process
            # ever existed; preserve conservative launch state.
            record.update(status="launch_failed")
            _command_state(journal, **record)
        if isinstance(exc, subprocess.TimeoutExpired):
            raise Blocked(f"{name} timed out; logs: {logs}") from exc
        if isinstance(exc, OSError):
            raise Blocked(f"{name} execution failed: {exc}; logs: {logs}") from exc
        raise
    return CommandResult(proc.returncode, stdout, stderr, time.monotonic() - started)


def terminate_tree(proc):
    try:
        if os.name == "nt":
            taskkill = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "taskkill.exe"
            subprocess.run([str(taskkill), "/PID", str(proc.pid), "/T", "/F"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=10, check=False)
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        pass
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


def excerpt(path: Path, limit: int = 4000) -> str:
    """Keep head and tail, explicitly mark truncation; raw file stays available."""
    with path.open("rb") as stream:
        first = stream.read(limit)
        if len(first) < limit or not stream.read(1):
            return first.decode("utf-8", errors="replace")
        stream.seek(-limit // 2, 2)
        tail = stream.read()
    return (first[:limit // 2].decode("utf-8", errors="replace")
            + "\n[... truncated; inspect raw log ...]\n"
            + tail.decode("utf-8", errors="replace"))


def compact_diagnostics(path: Path, limit: int = 2500) -> str:
    """Collapse repeated consecutive lines within bounded excerpts, never raw logs."""
    lines = excerpt(path, limit).splitlines()
    output = []
    previous = None
    count = 0
    for line in lines:
        if count and line == previous:
            count += 1
            continue
        if count > 1:
            output.append(f"[previous line repeated {count - 1} times]")
        output.append(line)
        previous, count = line, 1
    if count > 1:
        output.append(f"[previous line repeated {count - 1} times]")
    return "\n".join(output)


def automation_cost(*, count: int, direct: float, setup: float,
                    per_run: float, maintenance: float = 0,
                    margin: float = 0.2) -> dict:
    """Use one consistent unit, e.g. weighted tokens or dollars; never mix units."""
    values = (direct, setup, per_run, maintenance, margin)
    if (type(count) is not int or count < 1 or any(
            not math.isfinite(v) or v < 0 for v in values) or margin >= 1):
        raise ValueError("Require finite nonnegative estimates, count >= 1, margin < 1")
    direct_total = count * direct
    automated_total = setup + maintenance + count * per_run
    if not all(math.isfinite(v) for v in (direct_total, automated_total)):
        raise ValueError("Estimates exceed representable range")
    return {
        "direct": direct_total, "automated": automated_total,
        "savings": direct_total - automated_total,
        "break_even": (math.floor((setup + maintenance) / (direct - per_run)) + 1
                       if direct > per_run else None),
        "decision": ("automate" if automated_total < direct_total * (1 - margin)
                     else "direct"),
        "estimated": True,
    }
