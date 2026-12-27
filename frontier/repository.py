"""Git evidence; no automatic commits, reset, checkout or push."""
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import subprocess
import tempfile
from uuid import uuid4

from .config import Blocked


def git(root: Path, *args: str, index: Path | None = None) -> bytes:
    env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0"}
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    try:
        result = subprocess.run(
            ["git", "--no-pager", "-C", str(root), *args],
            capture_output=True, check=True, timeout=60,
            env=env,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise Blocked(f"Git command failed: {args[0]}") from exc
    return result.stdout


def root_of(path: Path) -> Path:
    return Path(os.fsdecode(git(path, "rev-parse", "--show-toplevel").rstrip())).resolve()


def head(root: Path) -> str:
    return git(root, "rev-parse", "HEAD").decode().strip()


def status(root: Path) -> bytes:
    return git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignore-submodules=none")


def state_dir(root: Path) -> Path:
    path = Path(os.fsdecode(git(root, "rev-parse", "--absolute-git-dir").rstrip()))
    state = path / "frontier-orchestrator"
    state.mkdir(mode=0o700, exist_ok=True)
    if state.is_symlink():
        raise Blocked("Git-local state directory must not be a symlink")
    return state


@contextmanager
def exclusive_run(state: Path):
    """Atomically reserve a worktree; never automatically clear a stale lock."""
    lock = state / "active-run"
    try:
        lock.mkdir(mode=0o700)
    except FileExistsError as exc:
        raise Blocked(f"Another run owns this worktree, or a stale lock remains: {lock}") from exc
    # A unique marker prevents an obsolete owner from clearing a successor lock.
    marker = lock / ("owner-" + uuid4().hex)
    marker.touch(exist_ok=False)
    try:
        yield
    finally:
        if not marker.is_file() or marker.is_symlink():
            raise Blocked("Execution lock ownership changed; refusing to clear it")
        marker.unlink()
        lock.rmdir()


def check_index_visibility(root: Path):
    # Git otherwise omits edits to paths marked assume-unchanged or skip-worktree.
    entries = git(root, "ls-files", "-v", "-z")
    if any(entry[:1].islower() or entry.startswith(b"S ")
           for entry in entries.split(b"\0") if entry):
        raise Blocked("Hidden index entries (assume-unchanged or skip-worktree) require manual resolution")


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def file_digest(path: Path) -> str:
    """Hash large logs without allocating their full contents."""
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def evidence(root: Path, base: str, limit: int) -> tuple[str, str]:
    # Canonicalize both operands: macOS /var aliases and Windows junctions
    # can otherwise make a valid child appear outside its own repository.
    root = root.resolve()
    if head(root) != base:
        raise Blocked("HEAD changed during task; refusing acceptance")
    check_index_visibility(root)
    # Gitlinks do not include the actual nested repository diff. Until recursive
    # evidence is supported, refuse them rather than certify partial evidence.
    entries = git(root, "ls-files", "--stage", "-z")
    if any(entry.startswith(b"160000 ") for entry in entries.split(b"\0")):
        raise Blocked("Submodule repositories require explicit manual review")
    # Include index state separately so staging changes cannot reuse approval.
    staged = git(root, "diff", "--cached", "--binary", "--no-ext-diff", "--no-textconv", "--ignore-submodules=none", base, "--")
    diff = git(root, "diff", "--binary", "--no-ext-diff", "--no-textconv", "--ignore-submodules=none", base, "--")
    # Identical staged/worktree patches need not occupy the review context twice.
    index = b"[identical to worktree diff]\n" if staged and staged == diff else staged
    parts = [b"TRACKED WORKTREE DIFF\n", diff, b"\nINDEX DIFF\n", index]
    used = sum(map(len, parts))
    if used > limit or b"GIT binary patch" in diff or b"GIT binary patch" in staged:
        raise Blocked("Oversized or binary change; split task or arrange explicit review")
    names = git(root, "ls-files", "--others", "--exclude-standard", "-z")
    for name in names.split(b"\0"):
        if not name:
            continue
        path = root / os.fsdecode(name)
        if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(root):
            raise Blocked("Untracked nonregular file requires manual review")
        if path.stat().st_size > limit - used:
            raise Blocked("Untracked change exceeds review evidence limit")
        content = path.read_bytes()
        if b"\0" in content:
            raise Blocked("Untracked binary file requires manual review")
        part = b"\nUNTRACKED " + repr(os.fsdecode(name)).encode("utf-8") + b"\n" + content
        used += len(part)
        if used > limit:
            raise Blocked("Review evidence too large; split the task")
        parts.append(part)
    data = b"".join(parts)
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise Blocked("Non-UTF-8 changes require manual review") from exc
    fingerprint = digest(base.encode() + b"\0" + status(root) + b"\0" + digest(staged).encode() + b"\0" + data)
    return fingerprint, text

def reviewed_tree(root: Path, base: str) -> str:
    """Capture the prospective commit tree without changing the real index.

    Git writes normal content-addressed objects using its configured clean
    filters. The supervisor must verify the approved evidence before and after
    calling this helper. No commit, checkout, push or ref update is performed.
    """
    if head(root) != base:
        raise Blocked("HEAD changed before reviewed tree capture")
    if git(root, "diff", "--cached", "--name-only", "-z", base, "--"):
        raise Blocked("Tree capture requires unstaged reviewed changes")
    with tempfile.TemporaryDirectory(dir=state_dir(root)) as temp:
        index = Path(temp) / "index"
        git(root, "read-tree", base, index=index)
        git(root, "add", "-A", "--", ".", index=index)
        tree = git(root, "write-tree", index=index).decode("ascii").strip()
    if head(root) != base:
        raise Blocked("HEAD changed during reviewed tree capture")
    return tree
