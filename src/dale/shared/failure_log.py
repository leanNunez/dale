"""The one way a broad handler logs a failure it turns into a refusal (log D111, D114).

A handler that fails closed (a demo that cannot read its limits is paused, a gate that cannot
reserve admits nothing) must say why in the log, and must never put a customer's text, an
address or a token there. `fail_closed` logs the class name and, when it is safe, the traceback.

A traceback prints the error's text and the text of every error it was raised from or while
handling (`__cause__` and `__context__`), so it is logged only when no error in that whole
chain quotes anyone. An error that wraps a driver error quotes the statement and its
parameters, and a parameter may be a customer's text or an address. Which errors those are is
the caller's decision: the shared kernel imports no SQLAlchemy (import contract 6), so a caller
that talks to a database passes `quotes`, a predicate over one error, and the helper applies it
over the chain. A handler that can receive an error built from a visitor's input passes
`class_only` and never logs a traceback.
"""

import logging
from collections.abc import Callable, Iterator


def chain(error: BaseException) -> Iterator[BaseException]:
    """`error` and every error behind it through `__cause__` and `__context__`, once each."""
    seen: set[int] = set()
    pending = [error]
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        yield current
        pending.extend(e for e in (current.__cause__, current.__context__) if e is not None)


def fail_closed(
    log: logging.Logger,
    what: str,
    error: BaseException,
    *,
    level: int = logging.ERROR,
    class_only: bool = False,
    quotes: Callable[[BaseException], bool] | None = None,
) -> None:
    """Logs `what: ErrorClass`; with the traceback unless `class_only` or `quotes` holds for
    any error in the chain (see the module docstring)."""
    name = type(error).__name__
    if class_only or (quotes is not None and any(quotes(e) for e in chain(error))):
        log.log(level, "%s: %s", what, name)
    else:
        log.log(level, "%s: %s", what, name, exc_info=error)
