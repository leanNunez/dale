"""`purge` on real Postgres as `dale_app` (O9 S9.3, S9.4, S9.6; log D140-D143, D146): the expired
transcripts and the old daily counters, or one conversation by the reference the page shows;
output of counts only, a malformed reference or a failed store leaves everything in place."""

from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy import Engine

from dale.apps.demo import tables as t
from dale.apps.demo.cli import URL_VARIABLE, main
from dale.shared.clock import FrozenClock
from tests.conftest import role_url
from tests.integration.conftest import seed

pytestmark = pytest.mark.integration
NOW = datetime(2026, 11, 27, 12, tzinfo=UTC)  # 09:00 on 2026-11-27 in Buenos Aires
TEXT, SESSION, SUBJECT = "Quiero 40 cajas, mi DNI es 30111222", b"\xab" * 32, b"\xcd" * 32
AGES = {"31 days": timedelta(days=31), "30 days": timedelta(days=30), "29 days": timedelta(days=29)}


def clear(owner: Engine) -> None:
    with owner.begin() as conn:
        for table in (t.transcript_event, t.transcript, t.counter):
            conn.execute(sa.delete(table))


@pytest.fixture
def owner(engines: dict[str, Engine]) -> Iterator[Engine]:
    seed(engines)
    clear(engines["dale_owner"])
    yield engines["dale_owner"]
    clear(engines["dale_owner"])
    seed(engines)


def add(owner: Engine, age: timedelta, events: int = 2) -> UUID:
    ref = uuid4()
    head = {"conversation_ref": ref, "session_hash": SESSION, "notice_version": 1}
    with owner.begin() as conn:
        conn.execute(
            sa.insert(t.transcript).values(
                **head, brain_conversation_id=uuid4(), started_at=NOW - age
            )
        )
        rows = [{"conversation_ref": ref, "seq": n, "kind": "customer_text", "at": NOW - age}
                | {"body": {"text": TEXT}} for n in range(events)]  # fmt: skip
        conn.execute(sa.insert(t.transcript_event), rows)
    return ref


def count(owner: Engine, table: sa.Table, ref: UUID | None = None) -> int:
    query = sa.select(sa.func.count()).select_from(table)
    if ref is not None:
        query = query.where(table.c.conversation_ref == ref)
    with owner.connect() as conn:
        return int(conn.execute(query).scalar_one())


def refs(owner: Engine) -> set[UUID]:
    with owner.connect() as conn:
        return set(conn.execute(sa.select(t.transcript.c.conversation_ref)).scalars())


def add_counters(owner: Engine, *days: date) -> None:
    values = [{"day": day, "kind": "ip_turns", "subject": SUBJECT, "count": 3} for day in days]
    with owner.begin() as conn:
        conn.execute(sa.insert(t.counter), values)


def counter_days(owner: Engine) -> set[date]:
    with owner.connect() as conn:
        return set(conn.execute(sa.select(t.counter.c.day)).scalars())


def purge(
    capsys: pytest.CaptureFixture[str],
    *argv: str,
    role: str = "dale_app",
    now: datetime = NOW,
    **env: str,
) -> tuple[int, str]:
    environment = {URL_VARIABLE: role_url(role), **env}
    code = main(["purge", *argv], environment, clock=FrozenClock(now))
    out, err = capsys.readouterr()
    for secret in (role_url(role), "127.0.0.1", TEXT, "30111222", SESSION.hex(), SUBJECT.hex()):
        assert secret not in out + err
    return code, out + err


def test_expired_deletes_only_what_is_older_than_the_retention(
    owner: Engine, capsys: pytest.CaptureFixture[str]
) -> None:  # S9.3
    old, edge, recent = (add(owner, AGES[age]) for age in AGES)
    older = add(owner, timedelta(days=30, seconds=1), events=3)
    assert purge(capsys, "--expired") == (0, "purge: 2 transcripts, 5 events, 0 counters deleted\n")
    assert refs(owner) == {edge, recent}  # exactly 30 days is kept: strictly older goes
    assert count(owner, t.transcript_event) == 4
    assert count(owner, t.transcript_event, old) == count(owner, t.transcript_event, older) == 0


def test_expired_deletes_the_counters_older_than_two_business_days(
    owner: Engine, capsys: pytest.CaptureFixture[str]
) -> None:  # log D142
    add_counters(owner, *(date(2026, 11, day) for day in (23, 24, 25, 26, 27)))
    assert purge(capsys, "--expired") == (0, "purge: 0 transcripts, 0 events, 2 counters deleted\n")
    assert counter_days(owner) == {date(2026, 11, day) for day in (25, 26, 27)}


def test_the_counters_are_kept_by_the_buenos_aires_day(
    owner: Engine, capsys: pytest.CaptureFixture[str]
) -> None:  # log D146: at 01:00 UTC on the 28th it is still the 27th there
    add_counters(owner, *(date(2026, 11, day) for day in (24, 25, 26, 27, 28)))
    late = datetime(2026, 11, 28, 1, tzinfo=UTC)
    said = "purge: 0 transcripts, 0 events, 1 counters deleted\n"
    assert purge(capsys, "--expired", now=late) == (0, said)
    assert counter_days(owner) == {date(2026, 11, day) for day in (25, 26, 27, 28)}


def test_the_retention_is_the_demo_setting(
    owner: Engine, capsys: pytest.CaptureFixture[str]
) -> None:
    eight, six = add(owner, timedelta(days=8)), add(owner, timedelta(days=6))
    assert purge(capsys, "--expired", DALE_DEMO_RETENTION_DAYS="7")[0] == 0
    assert refs(owner) == {six} and eight not in refs(owner)
    for bad in ("0", "x", "366"):  # a bad setting stops the command before any delete
        assert purge(capsys, "--expired", DALE_DEMO_RETENTION_DAYS=bad)[0] == 2
    assert refs(owner) == {six}


def test_a_conversation_is_deleted_by_its_reference_and_the_others_stay(
    owner: Engine, capsys: pytest.CaptureFixture[str]
) -> None:  # S9.4, S9.6
    target, other = add(owner, timedelta(hours=1), 3), add(owner, timedelta(hours=1))
    old = add(owner, AGES["31 days"])  # a purge by reference does not expire the rest
    add_counters(owner, date(2026, 11, 20))
    code, said = purge(capsys, "--conversation", str(target).upper())
    assert (code, said) == (0, "purge: 1 transcripts, 3 events deleted\n")
    assert refs(owner) == {other, old}
    assert count(owner, t.transcript_event, target) == 0
    assert count(owner, t.transcript_event, other) == 2
    assert counter_days(owner) == {date(2026, 11, 20)}


def test_an_unknown_reference_deletes_nothing_and_says_so(
    owner: Engine, capsys: pytest.CaptureFixture[str]
) -> None:  # log D141
    kept = add(owner, timedelta(hours=1))
    assert purge(capsys, "--conversation", str(uuid4())) == (
        0,
        "purge: 0 transcripts, 0 events deleted\n",
    )
    assert refs(owner) == {kept}


@pytest.mark.parametrize(
    "reference", ["", "not-a-uuid", "{%s}", "urn:uuid:%s", "%s ", "%s-0", "%s;DROP TABLE x"]
)
def test_a_malformed_reference_exits_with_an_error_and_deletes_nothing(
    owner: Engine, capsys: pytest.CaptureFixture[str], reference: str
) -> None:
    kept = add(owner, AGES["31 days"])
    reference = reference.replace("%s", str(kept))
    code, said = purge(capsys, "--conversation", reference)
    assert code == 2 and refs(owner) == {kept}
    assert "reference" in said and (not reference or reference not in said)


@pytest.mark.parametrize("argv", [[], ["--expired", "--conversation", str(uuid4())]])
def test_exactly_one_of_expired_and_conversation_is_required(
    owner: Engine, capsys: pytest.CaptureFixture[str], argv: list[str]
) -> None:
    kept = add(owner, AGES["31 days"])
    assert purge(capsys, *argv)[0] == 2
    assert refs(owner) == {kept}


def test_a_store_failure_exits_one_and_names_the_class_only(
    owner: Engine, capsys: pytest.CaptureFixture[str]
) -> None:
    kept = add(owner, AGES["31 days"])
    for argv in (["--expired"], ["--conversation", str(kept)]):
        code, said = purge(capsys, *argv, role="dale_verifier")  # no USAGE on the schema
        assert code == 1 and said.startswith("purge failed: ")
    assert refs(owner) == {kept}
