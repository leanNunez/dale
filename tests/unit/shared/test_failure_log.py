"""`fail_closed` (log D111, D114): the class name always, the traceback only when no error in
the chain quotes a statement's parameters (the caller's predicate decides), and never when the
handler may hold a customer's text."""

import logging

import pytest
import sqlalchemy as sa

from dale.shared.failure_log import chain, fail_closed

LOG = logging.getLogger("dale.test.failure_log")
TEXT = "zorzal-7c1e quiero yerba"


def quotes(error: BaseException) -> bool:
    return isinstance(error, sa.exc.StatementError)  # what the apps pass (log D114)


def driver_error() -> sa.exc.DBAPIError:
    return sa.exc.OperationalError("INSERT INTO t VALUES (%s)", (TEXT,), Exception(TEXT))


def logged(caplog: pytest.LogCaptureFixture, error: BaseException, **how: object) -> str:
    with caplog.at_level(logging.DEBUG, logger=LOG.name):
        fail_closed(LOG, "the thing failed", error, **how)  # type: ignore[arg-type]
    return caplog.text


def test_a_driver_error_logs_its_class_and_never_its_text_or_a_traceback(
    caplog: pytest.LogCaptureFixture,
) -> None:
    text = logged(caplog, driver_error(), quotes=quotes)
    assert "the thing failed: OperationalError" in text
    assert TEXT not in text and "Traceback" not in text
    assert [r.levelno for r in caplog.records] == [logging.ERROR]


def test_an_error_raised_from_a_driver_error_logs_the_class_only(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The traceback would print the cause's text, parameters included."""
    try:
        try:
            raise driver_error()
        except sa.exc.OperationalError as cause:
            raise RuntimeError("the read failed") from cause
    except RuntimeError as error:
        text = logged(caplog, error, quotes=quotes)
    assert "the thing failed: RuntimeError" in text
    assert TEXT not in text and "Traceback" not in text


def test_an_error_raised_while_handling_a_driver_error_logs_the_class_only(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """`raise` inside an `except` links the driver error as `__context__`, and the traceback
    prints it too."""
    try:
        try:
            raise driver_error()
        except sa.exc.OperationalError:
            raise RuntimeError("the read failed")  # noqa: B904
    except RuntimeError as error:
        text = logged(caplog, error, quotes=quotes)
    assert "the thing failed: RuntimeError" in text
    assert TEXT not in text and "Traceback" not in text


def test_a_chain_that_loops_back_on_itself_ends(caplog: pytest.LogCaptureFixture) -> None:
    first, second = RuntimeError("first"), RuntimeError("second")
    first.__cause__, second.__context__ = second, first
    assert "RuntimeError: second" in logged(caplog, first, quotes=quotes)  # the traceback
    assert [type(e) for e in chain(first)] == [RuntimeError, RuntimeError]


def test_a_chain_with_no_driver_error_adds_its_traceback(caplog: pytest.LogCaptureFixture) -> None:
    try:
        try:
            raise OSError("the socket closed")
        except OSError as cause:
            raise RuntimeError("the read failed") from cause
    except RuntimeError as error:
        text = logged(caplog, error, quotes=quotes)
    assert "the thing failed: RuntimeError" in text and "Traceback" in text


def test_any_other_error_adds_its_traceback(caplog: pytest.LogCaptureFixture) -> None:
    try:
        raise sa.exc.TimeoutError("the pool is empty")
    except sa.exc.TimeoutError as error:
        text = logged(caplog, error, quotes=quotes)
    assert "the thing failed: TimeoutError" in text and "Traceback" in text


def test_with_no_predicate_the_traceback_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    assert "ValueError: x" in logged(caplog, ValueError("x"))  # the traceback prints the text


def test_a_handler_that_may_hold_the_customers_text_logs_the_class_only(
    caplog: pytest.LogCaptureFixture,
) -> None:
    text = logged(caplog, ValueError(TEXT), class_only=True, level=logging.WARNING)
    assert "the thing failed: ValueError" in text
    assert TEXT not in text and "Traceback" not in text
    assert [r.levelno for r in caplog.records] == [logging.WARNING]
