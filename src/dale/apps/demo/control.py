"""The kill switch (DD33, O5): the one row of `demo.control` holds `paused` and the reason of the
last pause, `initial`, `operator`, `reset` or `deploy`. Only the operator CLI and the host's own
reset change it; no HTTP route does (S5.4).

Fail closed: `read` raises `ControlUnreadableError` on any error, a missing row (the owner may
delete it), a NULL or a reason outside the set, and `paused` turns every such case into `True`
(S5.2). A write locks the row, checks it, and changes exactly one row, or raises
`ControlWriteError` (S6.2): a missing row is a failure, never a no-op. The row lock makes the
check and the write one step, so two writers never act on the same old state; a lock wait past
`lock_timeout` fails as busy.

- `pause("operator")` always takes the pause and its reason, so no reset or deploy resume can
  lift it (S11.5). `pause("reset")` and `pause("deploy")` apply only to a running demo; the
  outcome says whether the caller owns the pause. `pause("deploy")` also takes a `reset` pause
  over and asks for the reset again in the same write (log D158), so the reset never lifts a
  pause during a deploy and runs once the deploy resumes.
- `resume()` lifts any pause (the operator's). `resume(r)` lifts only a pause whose reason is
  `r`; a pause with another reason stays. `resume("deploy")` with a reset pending hands the
  pause back to `reset` instead (log D172), so the requested reset owns it and lifts it only on
  `ok`, and the old data is never served between the deploy and that reset.
- A call that finds the state already as asked changes nothing and succeeds (S6.3).
- The nightly reset (design §6) reads `reset_state` to decide whether it is due, and
  `finish_reset` records its result, clears a pending `reset` request and, on `ok`, lifts a
  pause whose reason is still `reset`, all in one write; a failure under a deploy that took the
  pause over keeps the request (log D158). The `reset` command only sets
  `reset_requested_at` (`request_reset`), which the host's scheduler polls (DD32).
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, NamedTuple

import sqlalchemy as sa

from dale.apps.demo.tables import REASONS, PauseReason, control
from dale.shared.clock import Clock

OPERATOR, RESET, DEPLOY = PauseReason.OPERATOR, PauseReason.RESET, PauseReason.DEPLOY
PAUSE_REASONS = (OPERATOR, RESET, DEPLOY)
LOCK_NOT_AVAILABLE = "55P03"  # SQLSTATE of a lock wait past `lock_timeout`
logger = logging.getLogger(__name__)


class ControlError(Exception):
    """The message names a cause or an error class, never a value from the environment."""


class ControlUnreadableError(ControlError):
    pass


class ControlWriteError(ControlError):
    pass


@dataclass(frozen=True, slots=True)
class ControlState:
    paused: bool
    reason: str
    changed_at: datetime


class Outcome(NamedTuple):
    changed: bool  # for a conditional pause: whether the caller owns it
    state: ControlState


class ResetState(NamedTuple):
    state: ControlState
    last_at: datetime | None  # when the last reset ended, whatever its result
    requested_at: datetime | None  # a `reset` command not yet run


type Change = Callable[[ResetState, datetime], dict[str, object] | None]  # None: as asked


def state_of(row: Any) -> ControlState:
    if row is None:
        raise ControlUnreadableError("the control row is missing")
    paused, reason, changed_at = row
    if not (isinstance(paused, bool) and reason in REASONS and isinstance(changed_at, datetime)):
        raise ControlUnreadableError("the control row holds an unknown state")
    return ControlState(paused, reason, changed_at)


_ONE = control.c.id == 1
_ROW = sa.select(control.c.paused, control.c.reason, control.c.changed_at).where(_ONE)
_STATE = ("paused", "reason", "changed_at")
_RESET = _ROW.add_columns(control.c.last_reset_at, control.c.reset_requested_at)


class SqlControl:
    def __init__(self, engine: sa.Engine, clock: Clock) -> None:
        self._engine, self._clock = engine, clock

    def read(self) -> ControlState:
        return self.reset_state().state

    def reset_state(self) -> ResetState:
        try:
            with self._engine.connect() as conn:
                row = conn.execute(_RESET).one_or_none()
        except Exception as error:
            raise ControlUnreadableError(_failure("read", error)) from None
        return _reset_state(row)

    def paused(self) -> bool:
        """The read before each conversation, turn, press and attempt: unreadable is paused."""
        try:
            return self.read().paused
        except ControlUnreadableError as error:
            logger.error("demo control unreadable, treated as paused: %s", error)
            return True

    def pause(self, reason: str = OPERATOR) -> Outcome:
        if reason not in PAUSE_REASONS:
            raise ValueError(f"not a pause reason: {reason}")

        def change(row: ResetState, now: datetime) -> dict[str, object] | None:
            state = row.state
            paused = {"paused": True, "reason": reason, "changed_at": now}
            if reason == DEPLOY and state.paused and state.reason == RESET:
                return paused | {"reset_requested_at": now}  # the deploy takes it over (D158)
            taken = state.paused and (reason != OPERATOR or state.reason == OPERATOR)
            return None if taken else paused

        return self._write(change)

    def resume(self, if_reason: str | None = None) -> Outcome:
        def change(row: ResetState, now: datetime) -> dict[str, object] | None:
            if not (row.state.paused and if_reason in (None, row.state.reason)):
                return None
            if if_reason == DEPLOY and row.requested_at is not None:
                return {"reason": RESET, "changed_at": now}  # the pending reset's now (D172)
            return {"paused": False, "changed_at": now}

        return self._write(change)

    def request_reset(self) -> Outcome:
        return self._write(lambda s, now: {"reset_requested_at": now})

    def finish_reset(self, result: str) -> Outcome:
        """Records `result` now and clears a request; an `ok` lifts a pause whose reason is still
        `reset`, the reset's own, and no other (S11.5). A failure after a deploy took the pause
        over keeps the request, so the reset runs again after the deploy (log D158)."""

        def change(row: ResetState, now: datetime) -> dict[str, object]:
            state = row.state
            done = {"last_reset_result": result, "last_reset_at": now, "reset_requested_at": None}
            if result != "ok" and state.reason == DEPLOY:
                del done["reset_requested_at"]
            if result == "ok" and state.paused and state.reason == RESET:
                return done | {"paused": False, "changed_at": now}
            return done

        return self._write(change)

    def _write(self, change: Change) -> Outcome:
        try:
            with self._engine.begin() as conn:
                row = _reset_state(conn.execute(_RESET.with_for_update()).one_or_none())
                state = row.state
                if (values := change(row, self._clock.now())) is None:
                    return Outcome(False, state)
                if conn.execute(sa.update(control).where(_ONE).values(values)).rowcount != 1:
                    raise ControlWriteError("the control row did not change")
        except ControlError as error:
            raise ControlWriteError(str(error)) from None
        except Exception as error:
            raise ControlWriteError(_failure("write", error)) from None
        return Outcome(True, state_of([values.get(k, getattr(state, k)) for k in _STATE]))


def _reset_state(row: Any) -> ResetState:
    if row is None:
        raise ControlUnreadableError("the control row is missing")
    return ResetState(state_of(row[:3]), row.last_reset_at, row.reset_requested_at)


def _failure(doing: str, error: Exception) -> str:
    """A lock wait past `lock_timeout` is busy; anything else, the class only (a driver message
    may hold the host or the role)."""
    name = type(error).__name__
    if getattr(getattr(error, "orig", None), "sqlstate", None) == LOCK_NOT_AVAILABLE:
        return f"the control row is busy: another write holds it ({name})"
    return f"cannot {doing} the control row: unreachable or failed ({name})"
