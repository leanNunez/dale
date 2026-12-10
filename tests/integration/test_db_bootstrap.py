"""`db/roles.sql` and `db/bootstrap.sql` run by a role that is not a superuser (slice H2, log
D201, D215-D217), as Supabase's `postgres` (`LOGIN CREATEROLE CREATEDB`) would run them.

Roles are cluster-wide and the session's database already uses the three Dale roles, so the
bootstrap role gets what PostgreSQL 16+ gives a `CREATEROLE` role over a role it creates: ADMIN
OPTION with neither INHERIT nor SET. The module undoes all it changes: its role, its databases and
the three passwords. The server trusts local connections, so a login proves the LOGIN attribute
and the stored SCRAM verifier proves the password. psql runs on the host (CI always has one).
"""

import base64
import hashlib
import hmac
import os
import secrets
import shutil
import subprocess
from collections.abc import Iterator
from typing import Any

import psycopg
import pytest
from alembic import command
from alembic.config import Config

from tests.conftest import ROLES, ROOT, admin_url

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        shutil.which("psql") is None and not os.environ.get("CI"),
        reason="psql is not on PATH (CI has it, so there this test fails instead)",
    ),
]

BOOT = "dale_test_bootstrap"  # stands in for Supabase's postgres
SCRATCH = "dale_test_bootstrap"
PASSWORDS = ("DALE_OWNER_PASSWORD", "DALE_APP_PASSWORD", "DALE_VERIFIER_PASSWORD")


def url(role: str, password: str, driver: str = "postgresql") -> str:
    target = admin_url().set(drivername=driver, username=role, password=password)
    return target.set(database=SCRATCH).render_as_string(hide_password=False)


def admin(sql: str) -> list[tuple[Any, ...]]:
    """The test server's superuser, as tests/conftest.py uses it."""
    target = admin_url().set(drivername="postgresql").render_as_string(hide_password=False)
    with psycopg.connect(target, autocommit=True) as conn:
        cur = conn.execute(sql.encode())  # bytes: sent as-is, no parameters
        return cur.fetchall() if cur.description else []


def psql(script: str, env: dict[str, str], database: str = SCRATCH) -> None:
    """Runs `db/<script>` as BOOT; raises with psql's stderr when it fails."""
    target = admin_url()
    env = {
        "PATH": os.environ["PATH"],
        "PGHOST": str(target.host),
        "PGPORT": str(target.port or 5432),
        "PGUSER": BOOT,
        "PGDATABASE": "postgres",
        **env,
    }
    args = ["psql", "-X", "-v", "ON_ERROR_STOP=1", "-v", f"dbname={database}"]
    done = subprocess.run(
        [*args, "-f", str(ROOT / "db" / script)], env=env, capture_output=True, text=True
    )
    if done.returncode:
        raise subprocess.CalledProcessError(done.returncode, args, done.stdout, done.stderr)


def snapshot() -> list[list[tuple[Any, ...]]]:
    """Every attribute, password, setting and membership of the Dale roles."""
    names = "('dale_owner', 'dale_app', 'dale_verifier')"
    return [
        admin(f"""SELECT a.*, s.setconfig FROM pg_authid a LEFT JOIN pg_db_role_setting s
                  ON s.setrole = a.oid AND s.setdatabase = 0
                  WHERE a.rolname IN {names} ORDER BY a.rolname"""),
        admin(f"""SELECT roleid::regrole::text, member::regrole::text, grantor::regrole::text,
                  admin_option, inherit_option, set_option FROM pg_auth_members
                  WHERE roleid::regrole::text IN {names} ORDER BY 1, 2, 3"""),
    ]


def scram_matches(verifier: str, password: str) -> bool:
    """`SCRAM-SHA-256$<iterations>:<salt>$<StoredKey>:<ServerKey>` (RFC 5802) for a password."""
    method, iterations_salt, keys = verifier.split("$")
    iterations, salt = iterations_salt.split(":")
    salted = hashlib.pbkdf2_hmac(
        "sha256", password.encode(), base64.b64decode(salt), int(iterations)
    )
    stored = hashlib.sha256(hmac.digest(salted, b"Client Key", "sha256")).digest()
    return method == "SCRAM-SHA-256" and stored == base64.b64decode(keys.split(":")[0])


def drop_all() -> None:
    for database in (SCRATCH, f"{SCRATCH}_refused"):
        admin(f"DROP DATABASE IF EXISTS {database} WITH (FORCE)")
    admin(f"DROP ROLE IF EXISTS {BOOT}")
    admin("; ".join(f"ALTER ROLE {role} PASSWORD NULL" for role in ROLES))


@pytest.fixture(scope="module")
def passwords(migrated_db: None) -> Iterator[dict[str, str]]:
    """The bootstrap run once as BOOT; the role of each password."""
    drop_all()  # whatever an interrupted run left
    admin(f"CREATE ROLE {BOOT} LOGIN CREATEROLE CREATEDB NOSUPERUSER")
    admin(f"GRANT {', '.join(ROLES)} TO {BOOT} WITH ADMIN TRUE, INHERIT FALSE, SET FALSE")
    values = {role: secrets.token_urlsafe(24) for role in ROLES}
    try:
        psql("bootstrap.sql", dict(zip(PASSWORDS, values.values(), strict=True)))
        yield values
    finally:
        drop_all()


def test_roles_hold_no_attribute_beyond_login(passwords: dict[str, str]) -> None:
    rows = admin(f"""SELECT rolname, rolsuper, rolreplication, rolbypassrls, rolcreatedb,
                     rolcreaterole, rolcanlogin, rolconfig FROM pg_roles
                     WHERE rolname IN {tuple(ROLES)} ORDER BY rolname""")
    readonly = ["default_transaction_read_only=on"]
    assert rows == [
        ("dale_app", False, False, False, False, False, True, None),
        ("dale_owner", False, False, False, False, False, True, None),
        ("dale_verifier", False, False, False, False, False, True, readonly),
    ]


def test_each_role_logs_in_with_its_password(passwords: dict[str, str]) -> None:
    for role, password in passwords.items():
        with psycopg.connect(url(role, password)) as conn:
            assert conn.execute("SELECT current_user").fetchone() == (role,)
            readonly = conn.execute("SHOW default_transaction_read_only").fetchone()
        assert readonly == ("on" if role == "dale_verifier" else "off",)
        [(verifier,)] = admin(f"SELECT rolpassword FROM pg_authid WHERE rolname = '{role}'")
        assert scram_matches(verifier, password)


def test_database_is_the_owners_and_migrates(passwords: dict[str, str]) -> None:
    owner = f"SELECT datdba::regrole::text FROM pg_database WHERE datname = '{SCRATCH}'"
    assert admin(owner) == [("dale_owner",)]
    target = url("dale_owner", passwords["dale_owner"], "postgresql+psycopg")
    command.upgrade(Config(toml_file=ROOT / "pyproject.toml", attributes={"url": target}), "head")


def test_bootstrap_role_keeps_no_use_of_the_owner(passwords: dict[str, str]) -> None:
    """The SET membership the database's creation needed is revoked (log D216)."""
    has = admin(
        f"SELECT pg_has_role('{BOOT}', 'dale_owner', p) FROM unnest(ARRAY['SET', 'USAGE']) p"
    )
    assert has == [(False,), (False,)]


def test_roles_sql_twice_changes_nothing(passwords: dict[str, str]) -> None:
    before = snapshot()
    psql("roles.sql", {})
    assert snapshot() == before


@pytest.mark.parametrize("value", ["", None], ids=["empty", "unset"])
@pytest.mark.parametrize("missing", PASSWORDS)
def test_a_missing_password_changes_nothing_and_shows_no_other(
    passwords: dict[str, str], missing: str, value: str | None
) -> None:
    before = snapshot()
    others = {name: f"other-{secrets.token_hex(8)}" for name in PASSWORDS if name != missing}
    env = others if value is None else {**others, missing: value}
    with pytest.raises(subprocess.CalledProcessError) as err:
        psql("bootstrap.sql", env, database=f"{SCRATCH}_refused")
    output = err.value.stdout + err.value.stderr
    assert f"set {missing}" in output
    assert not [name for name, secret in others.items() if secret in output]
    assert admin(f"SELECT 1 FROM pg_database WHERE datname = '{SCRATCH}_refused'") == []
    assert snapshot() == before


def test_a_failed_create_still_revokes_the_membership(passwords: dict[str, str]) -> None:
    """A rerun over the existing database fails, and the runner keeps no SET (log D217)."""
    with pytest.raises(subprocess.CalledProcessError) as err:
        psql("bootstrap.sql", dict(zip(PASSWORDS, passwords.values(), strict=True)))
    assert "already exists" in err.value.stderr
    assert admin(f"SELECT pg_has_role('{BOOT}', 'dale_owner', 'SET')") == [(False,)]


@pytest.mark.parametrize("attribute", ["SUPERUSER", "REPLICATION", "BYPASSRLS"])
def test_roles_sql_raises_over_a_privileged_role(migrated_db: None, attribute: str) -> None:
    """Run by a superuser, as in dev and CI: the check replaces the dropped NOSUPERUSER."""
    admin(f"ALTER ROLE dale_app {attribute}")
    try:
        with pytest.raises(psycopg.errors.RaiseException, match="dale_app"):
            admin((ROOT / "db" / "roles.sql").read_text())
    finally:
        admin(f"ALTER ROLE dale_app NO{attribute}")
