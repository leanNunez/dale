"""Integration fixtures and database helpers shared by the integration tests (R2.2, log D116)."""

import time
from collections.abc import Iterator
from datetime import UTC, datetime

import pytest
import sqlalchemy as sa
from sqlalchemy import Engine, create_engine

from dale.apps.demo.tables import control
from dale.brain.infrastructure import tables as brain
from dale.erp_sim.infrastructure import tables as erp
from dale.erp_sim.infrastructure.seed import reseed
from tests.conftest import TEST_DB, admin_url

SEEDED = datetime(2026, 11, 26, 12, tzinfo=UTC)  # the `changed_at` of the control row `seed` writes


@pytest.fixture(scope="module")
def app(engines: dict[str, Engine]) -> Iterator[Engine]:
    """The app-role engine with El Hornero seeded; every erp row (any company a test adds too)
    is removed afterwards, because other modules (test_constraints) reuse the same slug."""
    reseed(engines["dale_app"])
    yield engines["dale_app"]
    with engines["dale_app"].begin() as conn:
        for table in reversed(erp.METADATA.sorted_tables):  # children first
            conn.execute(sa.delete(table))


def clear_conversations(app: Engine) -> None:
    """Removes every brain row (the brain's reset, B24) and every order."""
    with app.begin() as conn:
        for table in (
            *reversed(brain.METADATA.sorted_tables),
            erp.sales_order_line,
            erp.sales_order,
        ):
            conn.execute(sa.delete(table))


@pytest.fixture
def db(app: Engine) -> Iterator[Engine]:
    """The seeded app engine, cleared of conversations and orders afterwards, so a reused
    proposal id finds no stored order."""
    yield app
    clear_conversations(app)


def seed(engines: dict[str, Engine]) -> None:
    """The migration's control row, `paused, initial`, replacing whatever a test left."""
    with engines["dale_owner"].begin() as conn:
        conn.execute(sa.delete(control))
        row = {"id": 1, "paused": True, "reason": "initial", "changed_at": SEEDED}
        conn.execute(sa.insert(control).values(row))


def waiting_on_a_lock(count: int) -> None:
    """Returns once `count` app-role statements wait on a row lock together."""
    admin = create_engine(admin_url().set(database=TEST_DB))
    query = sa.text(
        "SELECT count(*) FROM pg_stat_activity"
        " WHERE usename = 'dale_app' AND wait_event_type = 'Lock'"
    )
    try:
        for _ in range(200):
            with admin.connect() as conn:
                if conn.scalar(query) == count:
                    return
            time.sleep(0.025)
        raise AssertionError(f"{count} attempts never waited on the ledger row together")
    finally:
        admin.dispose()
