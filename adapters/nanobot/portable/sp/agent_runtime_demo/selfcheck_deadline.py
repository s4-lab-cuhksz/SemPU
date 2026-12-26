"""Per-call self-check deadline; business and child calls have no override."""
from contextlib import contextmanager
from contextvars import ContextVar
import time

_DEADLINE = ContextVar('semserve_selfcheck_deadline', default=None)

class SelfcheckDeadlineExceeded(RuntimeError):
    pass

def current_deadline():
    return _DEADLINE.get()

def bounded_timeout(default):
    deadline = current_deadline()
    if deadline is None:
        return default
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise SelfcheckDeadlineExceeded('selfcheck_budget_exhausted: no request may start after the deadline')
    return min(default, remaining)

@contextmanager
def deadline_scope(deadline):
    token = _DEADLINE.set(deadline)
    try:
        yield
    finally:
        _DEADLINE.reset(token)
