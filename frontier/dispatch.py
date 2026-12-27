"""Deterministic reservation and context preparation; no model execution."""
from dataclasses import dataclass

from .agents import AgentRegistry
from .assignment_context import compile_assignment, DEFAULT_CONTEXT_BYTES
from .config import Blocked
from .knowledge import shared_state_dir
from .repository import exclusive_run, state_dir


@dataclass(frozen=True)
class PreparedAssignment:
    """Supervisor-only object. Send only context to the provider."""
    agent: str
    task: str
    revision: int
    token: str
    context: str


def prepare_next(root, verified, *, required=None, seconds=900,
                 max_bytes=DEFAULT_CONTEXT_BYTES):
    """Reserve one ready task and compile its context, without launching a process.

    The verified mapping is an internal trusted-supervisor input, not an agent
    claim. Until receipt integration exists, do not expose this through the CLI.
    """
    registry = AgentRegistry(shared_state_dir(root))
    lease = registry.reserve_next(verified, seconds=seconds)
    return _prepare(root, registry, lease, required, max_bytes)


def prepare_verified_next(root, settings, *, target_branch, required=None,
                          seconds=900, max_bytes=DEFAULT_CONTEXT_BYTES):
    """Prepare from the authoritative ledger, without accepting caller receipts."""
    registry = AgentRegistry(shared_state_dir(root))
    with exclusive_run(state_dir(root)):
        lease = registry.reserve_verified(root, target_branch, settings, required,
                                          seconds=seconds)
        return _prepare(root, registry, lease, required, max_bytes)


def _prepare(root, registry, lease, required, max_bytes):
    if lease is None:
        return None
    agent, token = lease["agent"], lease["token"]
    try:
        context = compile_assignment(root, agent, token, required=required, max_bytes=max_bytes)
    except Exception:
        # No worker has been launched by this function, so it is safe to release.
        registry.release(agent, token, confirmed_stopped=True)
        raise
    return PreparedAssignment(agent, lease["task"], lease["revision"], token, context)


def revalidate(root, prepared, *, required=None, max_bytes=DEFAULT_CONTEXT_BYTES):
    """Recompile immediately before launch and refuse any changed context.

    This is still a snapshot check, not a filesystem lock or acceptance gate.
    """
    current = compile_assignment(root, prepared.agent, prepared.token,
                                 required=required, max_bytes=max_bytes)
    if current != prepared.context:
        raise Blocked("Prepared assignment context changed")
