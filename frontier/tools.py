"""Low-cost deterministic tools, bounded diagnostics and automation economics."""
from dataclasses import dataclass
import math
import os
import signal
from pathlib import Path
import subprocess
import time

from .config import Blocked


@dataclass(frozen=True)
class CommandResult:
    code: int
    stdout: Path
    stderr: Path
    seconds: float


def run_command(argv: list[str], root: Path, logs: Path, name: str,
                timeout: int, prompt: str | None = None) -> CommandResult:
    stdout, stderr = logs / f"{name}.out", logs / f"{name}.err"
    started = time.monotonic()
    try:
        with stdout.open("wb") as out, stderr.open("wb") as err:
            # Direct execution, separate process group on Unix. On Windows,
            # taskkill /T is best-effort because descendants can detach.
            proc = subprocess.Popen(argv, cwd=root, stdin=subprocess.PIPE,
                                    stdout=out, stderr=err, start_new_session=os.name != "nt")
            try:
                proc.communicate(prompt.encode() if prompt is not None else b"", timeout=timeout)
            except (subprocess.TimeoutExpired, KeyboardInterrupt):
                terminate_tree(proc)
                raise
    except subprocess.TimeoutExpired as exc:
        raise Blocked(f"{name} timed out; logs: {logs}") from exc
    except OSError as exc:
        raise Blocked(f"{name} could not start: {exc}") from exc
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
