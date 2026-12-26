"""Snapshots, fixtures and the two database logins, against a real Postgres."""

import asyncio
import re
import uuid

import asyncpg
import pytest
import pytest_asyncio
from mock_enterprise import seed as seed_module
from mock_enterprise import snapshots
from mock_enterprise.models import Base
from mock_enterprise.seed import seed
from mock_enterprise.snapshots import FixtureError, UnknownSnapshot
from sqlalchemy.engine import make_url

READER_PASSWORD = "reader-password-for-tests"
FIXTURE_PASSWORD = "fixture-password-for-tests"
NOTE = (
    "INSERT INTO claim_notes (claim_id, note_type, body, author_client, created_at) "
    "VALUES ('C-900001', 'customer_contact', '{}', 'fixture', now())"
)
POSTCODE = "UPDATE members SET postcode = '{}' WHERE member_id = 'M-900001'"


def _args(pg_url: str) -> dict:
    url = make_url(pg_url)
    return {
        "host": url.host,
        "port": url.port,
        "user": url.username,
        "password": url.password,
        "database": url.database,
    }


@pytest_asyncio.fixture
async def connect(pg_url):
    """Opens connections as the owner, or as another login; closes them all."""
    opened = []

    async def _connect(**login) -> asyncpg.Connection:
        conn = await asyncpg.connect(**{**_args(pg_url), **login})
        opened.append(conn)
        return conn

    yield _connect
    for conn in opened:
        if not conn.is_closed():
            await conn.close(timeout=5)


@pytest_asyncio.fixture
async def db(session, connect):
    """A seeded database with both logins, `base`, and another project's schema."""
    await seed(session, members=10)
    conn = await connect()
    await conn.execute(
        "DROP SCHEMA IF EXISTS gateway CASCADE; CREATE SCHEMA gateway;"
        "CREATE TABLE gateway.t (v text); INSERT INTO gateway.t VALUES ('before')"
    )
    await snapshots.ensure_roles(
        conn, reader_password=READER_PASSWORD, fixture_password=FIXTURE_PASSWORD
    )
    await snapshots.save_fresh_base(conn)
    yield conn
    await conn.execute("DROP SCHEMA IF EXISTS gateway CASCADE")


@pytest_asyncio.fixture
async def fixture_conn(db, connect):
    return await connect(user=snapshots.FIXTURE_ROLE, password=FIXTURE_PASSWORD)


async def dump(conn) -> dict:
    """Every row, in the order the database returns it, and every sequence."""
    state = {}
    for table in Base.metadata.sorted_tables:
        state[table.name] = [
            tuple(r) for r in await conn.fetch(f"SELECT * FROM public.{table.name}")
        ]
    sequences = await conn.fetch(
        "SELECT sequencename FROM pg_sequences WHERE schemaname = 'public'"
    )
    for (name,) in sequences:
        row = await conn.fetchrow(f"SELECT last_value, is_called FROM public.{name}")
        state[name] = tuple(row)
    return state


async def snapshot_names(conn) -> set[str]:
    rows = await conn.fetch("SELECT nspname FROM pg_namespace")
    return {r[0] for r in rows if r[0].startswith("snap_")}


async def test_restore_puts_back_every_table_and_sequence(
    db, client, write_headers, make_token
):
    # `client` reseeds the same tables with the same rows.
    await snapshots.save_fresh_base(db)
    before = await dump(db)
    assert sum(isinstance(v, tuple) for v in before.values()) == 5

    claim_key = str(uuid.uuid4())

    async def log_claim() -> str:
        response = await client.post(
            "/claims",
            json={
                "member_id": "M-900001",
                "policy_id": "P-900001",
                "procedure_code": "mri_scan",
                "amount_pence": 1000,
                "incident_date": "2026-01-02",
            },
            headers={**write_headers, "Idempotency-Key": claim_key},
        )
        assert response.status_code == 201, response.text
        return response.json()["claim_id"]

    first = await log_claim()
    response = await client.post(
        "/policies/P-900001/dependants",
        json={
            "first_name": "Test",
            "last_name": "Child",
            "dob": "2015-06-01",
            "relationship": "child",
        },
        headers={
            **make_token(["policies:write"]),
            "Idempotency-Key": str(uuid.uuid4()),
        },
    )
    assert response.status_code == 201, response.text
    await db.execute(NOTE.format("changed"))
    await db.execute(POSTCODE.format("ZZ1 1ZZ"))
    await db.execute("DELETE FROM payments; DELETE FROM coverage_rules")
    assert await dump(db) != before

    await snapshots.restore(db, "base")
    assert await dump(db) == before
    assert await log_claim() == first


async def test_every_sequence_in_the_schema_is_saved(db):
    saved = await db.fetch("SELECT name FROM snap_base._sequences")
    found = await db.fetch(
        "SELECT sequencename FROM pg_sequences WHERE schemaname = 'public'"
    )
    assert {r[0] for r in saved} == {r[0] for r in found}


async def test_restore_leaves_gateway_alone(db):
    await db.execute("INSERT INTO gateway.t VALUES ('after')")
    await snapshots.restore(db, "base")
    rows = await db.fetch("SELECT v FROM gateway.t")
    assert [r[0] for r in rows] == ["before", "after"]


async def test_save_replaces_an_earlier_snapshot(db):
    await db.execute(POSTCODE.format("ZZ1 1ZZ"))
    await snapshots.save(db, "mine")
    await db.execute(POSTCODE.format("ZZ2 2ZZ"))
    second = await dump(db)
    await snapshots.save(db, "mine")
    await snapshots.restore(db, "base")
    await snapshots.restore(db, "mine")
    assert await dump(db) == second


async def test_save_after_waiting_for_a_restore_sees_the_restored_rows(db, connect):
    """The wait must come before the read: a stale read would save emptied tables."""
    before = await dump(db)
    other = await connect()
    async with snapshots.exclusive(db):
        waiting = asyncio.create_task(snapshots.save(other, "late"))
        await asyncio.sleep(0.5)
        assert not waiting.done()
        await db.execute(POSTCODE.format("ZZ1 1ZZ"))
        await snapshots.restore(db, "base")
    await waiting
    await db.execute("TRUNCATE members CASCADE")
    await snapshots.restore(db, "late")
    assert await dump(db) == before


async def test_unknown_snapshot_raises(db):
    before = await dump(db)
    with pytest.raises(UnknownSnapshot):
        await snapshots.restore(db, "never-saved")
    assert await dump(db) == before


@pytest.mark.parametrize("name", ["", "A", "-a", "a b", "a" * 41, "a\n", 'a"; DROP'])
async def test_malformed_names_are_refused(db, name):
    with pytest.raises(ValueError):
        await snapshots.save(db, name)
    with pytest.raises(ValueError):
        await snapshots.restore(db, name)


async def test_another_projects_snap_schema_is_not_dropped(db):
    await db.execute("CREATE SCHEMA snap_theirs CREATE TABLE t (v int)")
    try:
        await snapshots.save_fresh_base(db)
        assert "snap_theirs" in await snapshot_names(db)
        with pytest.raises(asyncpg.DuplicateSchemaError):
            await snapshots.save(db, "theirs")
    finally:
        await db.execute("DROP SCHEMA snap_theirs CASCADE")


async def test_fixture_starts_from_base(db, fixture_conn):
    base = await dump(db)
    await db.execute(POSTCODE.format("ZZ1 1ZZ"))
    await db.execute(NOTE.format("earlier"))
    await snapshots.load_fixture(
        db, fixture_conn, f"{NOTE.format('one')}; {NOTE.format('two')}"
    )
    after = await dump(db)
    assert after["members"] == base["members"]
    extra = after["claim_notes"][len(base["claim_notes"]) :]
    assert [row[3] for row in extra] == ["one", "two"]
    assert extra[0][0] == base["claim_notes"][-1][0] + 1


async def test_fixture_may_truncate_and_use_sequences(db, fixture_conn):
    await snapshots.load_fixture(
        db,
        fixture_conn,
        "TRUNCATE claim_notes; SELECT nextval('claim_id_seq');"
        "SELECT setval('dependant_id_seq', 900000)",
    )
    after = await dump(db)
    assert after["claim_notes"] == []
    assert after["claim_id_seq"] == (800000, True)
    assert after["dependant_id_seq"] == (900000, True)


async def test_fixture_can_read_base(db, fixture_conn):
    await snapshots.load_fixture(
        db, fixture_conn, "SELECT count(*) FROM snap_base.members"
    )


async def test_failed_fixture_changes_nothing(db, fixture_conn):
    await db.execute(POSTCODE.format("ZZ1 1ZZ"))
    await db.execute(NOTE.format("earlier"))
    await db.execute("SELECT nextval('claim_id_seq'), nextval('claim_id_seq')")
    before = await dump(db)
    with pytest.raises(FixtureError, match='relation "no_such_table" does not exist'):
        await snapshots.load_fixture(
            db,
            fixture_conn,
            f"{NOTE.format('lost')}; SELECT nextval('dependant_id_seq');"
            "INSERT INTO no_such_table VALUES (1)",
        )
    assert await dump(db) == before


@pytest.mark.parametrize(
    "sql",
    [
        f"{NOTE.format('a')}; COMMIT; {NOTE.format('b')}",
        f"{NOTE.format('a')}; COMMIT",
        f"{NOTE.format('a')}; COMMIT; BEGIN; {NOTE.format('b')}",
        f"{NOTE.format('a')}; COMMIT; SELECT * FROM no_such_table",
        f"ROLLBACK; {NOTE.format('a')}",
        f"ROLLBACK; BEGIN; {NOTE.format('a')}; COMMIT; BEGIN; SELECT 1/0",
        f"{NOTE.format('a')}; COMMIT; SELECT pg_terminate_backend(pg_backend_pid())",
    ],
)
async def test_fixture_with_its_own_commit_is_refused(db, fixture_conn, sql):
    base = await dump(db)
    await db.execute(POSTCODE.format("ZZ1 1ZZ"))
    with pytest.raises(FixtureError, match="COMMIT"):
        await snapshots.load_fixture(db, fixture_conn, sql)
    assert await dump(db) == base


async def test_fixture_cannot_go_back_to_the_emptied_tables(db, fixture_conn):
    # "before_changes" was once the name of every call's savepoint.
    await db.execute(POSTCODE.format("ZZ1 1ZZ"))
    before = await dump(db)
    with pytest.raises(FixtureError, match='"before_changes" does not exist'):
        await snapshots.load_fixture(
            db, fixture_conn, "ROLLBACK TO SAVEPOINT before_changes"
        )
    assert await dump(db) == before


@pytest.mark.parametrize("sql", ["SELECT pg_sleep(30)", "COPY callbacks FROM STDIN"])
async def test_a_fixture_that_hangs_is_given_up(
    db, fixture_conn, connect, monkeypatch, sql
):
    monkeypatch.setattr(snapshots, "FIXTURE_TIMEOUT", 1)
    base = await dump(db)
    async with asyncio.timeout(20):
        with pytest.raises(FixtureError, match="longer than 1 seconds"):
            await snapshots.load_fixture(db, fixture_conn, sql)
    # Nothing is left locked, and the next call works.
    assert await dump(await connect()) == base
    again = await connect(user=snapshots.FIXTURE_ROLE, password=FIXTURE_PASSWORD)
    await snapshots.load_fixture(db, again, "SELECT 1")


async def test_failed_fixture_keeps_ids_committed_while_it_waited(
    db, fixture_conn, connect
):
    """An API request took an ID and committed while the fixture waited for locks."""
    api = await connect()
    async with api.transaction():
        await api.execute("LOCK TABLE members IN ACCESS SHARE MODE")
        fixture = asyncio.create_task(
            snapshots.load_fixture(db, fixture_conn, "SELECT 1/0")
        )
        await asyncio.sleep(0.5)
        assert not fixture.done()
        taken = await api.fetchval("SELECT nextval('claim_id_seq')")
        await api.execute(NOTE.format("committed"))
    with pytest.raises(FixtureError, match="division by zero"):
        await fixture
    assert await api.fetchval("SELECT nextval('claim_id_seq')") == taken + 1
    notes = await api.fetch("SELECT body FROM claim_notes ORDER BY note_id")
    assert notes[-1][0] == "committed"
    await api.execute(NOTE.format("no duplicate ID"))


async def test_cancelling_after_the_fixtures_own_commit_leaves_base(db, fixture_conn):
    base = await dump(db)
    await db.execute(POSTCODE.format("ZZ1 1ZZ"))
    task = asyncio.create_task(
        snapshots.load_fixture(
            db, fixture_conn, f"{NOTE.format('a')}; COMMIT; SELECT pg_sleep(30)"
        )
    )
    await asyncio.sleep(1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await dump(db) == base


async def test_cancelling_a_plain_fixture_changes_nothing(db, fixture_conn):
    await db.execute(POSTCODE.format("ZZ1 1ZZ"))
    await db.execute("SELECT nextval('claim_id_seq')")
    before = await dump(db)
    task = asyncio.create_task(
        snapshots.load_fixture(db, fixture_conn, "SELECT pg_sleep(30)")
    )
    await asyncio.sleep(1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await dump(db) == before


def _interrupt_first_setval(monkeypatch, interrupt):
    """Let the first round of setval run, then interrupt before the commit."""
    original, calls = snapshots._set_sequences, []

    async def interrupted(conn, state):
        await original(conn, state)
        calls.append(state)
        if len(calls) == 1:
            await interrupt(conn)

    monkeypatch.setattr(snapshots, "_set_sequences", interrupted)


async def _cancelled(conn):
    raise asyncio.CancelledError


async def _killed(conn):
    await conn.execute("SELECT pg_terminate_backend(pg_backend_pid())")


@pytest.mark.parametrize("operation", ["restore", "fixture"])
async def test_an_interrupted_setval_is_undone_with_the_rows(
    db, fixture_conn, monkeypatch, operation
):
    await db.execute(NOTE.format("earlier"))
    await db.execute("SELECT nextval('claim_id_seq'), nextval('claim_id_seq')")
    before = await dump(db)
    _interrupt_first_setval(monkeypatch, _cancelled)
    with pytest.raises(asyncio.CancelledError):
        if operation == "restore":
            await snapshots.restore(db, "base")
        else:
            await snapshots.load_fixture(db, fixture_conn, "SELECT 1")
    assert await dump(db) == before


async def test_a_restore_that_loses_its_connection_says_the_state_is_unknown(
    db, connect, monkeypatch
):
    """Rows roll back, sequences don't, and no connection is left to fix them."""
    base = await dump(db)
    await db.execute("SELECT nextval('claim_id_seq')")
    _interrupt_first_setval(monkeypatch, _killed)
    with pytest.raises(snapshots.StateUnknown):
        await snapshots.restore(await connect(), "base")
    await snapshots.restore(db, "base")
    assert await dump(db) == base


async def test_a_fixture_that_loses_its_connection_leaves_base(
    db, fixture_conn, monkeypatch
):
    base = await dump(db)
    await db.execute("SELECT nextval('claim_id_seq')")
    await db.execute(NOTE.format("earlier"))
    _interrupt_first_setval(monkeypatch, _killed)
    with pytest.raises(asyncpg.PostgresError):
        await snapshots.load_fixture(db, fixture_conn, "SELECT 1")
    assert await dump(db) == base


@pytest.mark.parametrize(
    "sql",
    [
        "CREATE TABLE public.x (v int)",
        "DROP TABLE public.members",
        "ALTER TABLE public.members ADD COLUMN x int",
        "TRUNCATE claim_notes RESTART IDENTITY",
        "SELECT * FROM gateway.t",
        "RESET ROLE; SELECT * FROM gateway.t",
        "DELETE FROM snap_base.members",
        "SELECT * FROM snap_other.members",
        "CREATE ROLE x",
    ],
)
async def test_fixture_cannot_leave_the_insurer(db, fixture_conn, sql):
    await snapshots.save(db, "other")
    before = await dump(db)
    with pytest.raises(FixtureError, match="permission denied|must be owner"):
        await snapshots.load_fixture(db, fixture_conn, sql)
    assert await dump(db) == before


async def test_reader_can_read_only_insurer_tables(db, connect):
    reader = await connect(user=snapshots.READER_ROLE, password=READER_PASSWORD)
    assert await dump(reader) == await dump(db)
    for sql in (
        POSTCODE.format("ZZ1 1ZZ"),
        "DELETE FROM payments",
        "TRUNCATE payments",
        "SELECT nextval('claim_id_seq')",
        "CREATE TABLE public.x (v int)",
        "SELECT * FROM gateway.t",
        "SELECT * FROM snap_base.members",
    ):
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await reader.execute(sql)


async def test_logins_have_no_special_rights(db):
    rows = await db.fetch(
        "SELECT rolsuper, rolcreaterole, rolcreatedb, rolreplication, rolbypassrls "
        "FROM pg_roles WHERE rolname IN ('insurer_reader', 'insurer_fixture')"
    )
    assert [tuple(r) for r in rows] == [(False,) * 5] * 2


async def test_passwords_change_and_never_appear_in_a_statement(db, connect):
    seen = []
    db.add_query_logger(lambda record: seen.append(record.query))
    await snapshots.ensure_roles(
        db, reader_password="a-new-reader-one", fixture_password="a-new-fixture-one"
    )
    assert any("PASSWORD" in q for q in seen)
    assert not [q for q in seen if "a-new-" in q]
    reader = await connect(user=snapshots.READER_ROLE, password="a-new-reader-one")
    assert await reader.fetchval("SELECT count(*) FROM members") == 11
    with pytest.raises(asyncpg.InvalidPasswordError):
        await connect(user=snapshots.READER_ROLE, password=READER_PASSWORD)


async def test_reseed_refreshes_base_and_keeps_the_reader(
    db, fixture_conn, connect, pg_url, monkeypatch, capsys
):
    await snapshots.save(db, "other")
    await db.execute(POSTCODE.format("ZZ1 1ZZ"))
    monkeypatch.setenv("DATABASE_URL", pg_url)
    monkeypatch.setenv("JWT_ISSUER", "http://unused.test")
    monkeypatch.setenv("JWKS_URL", "http://unused.test")
    await seed_module._main(reset=True, members=12)

    fresh = await dump(db)
    assert len(fresh["members"]) == 13
    assert await snapshot_names(db) == {"snap_base"}
    with pytest.raises(UnknownSnapshot):
        await snapshots.restore(db, "other")
    await db.execute(POSTCODE.format("ZZ2 2ZZ"))
    await snapshots.restore(db, "base")
    assert await dump(db) == fresh
    reader = await connect(user=snapshots.READER_ROLE, password=READER_PASSWORD)
    assert await dump(reader) == fresh
    await snapshots.load_fixture(db, fixture_conn, NOTE.format("after the reseed"))


async def test_startup_needs_no_superuser_and_no_admin_roles(
    db, connect, pg_url, monkeypatch, capsys
):
    """The managed-database form: host and login come from the PG* variables."""
    args = _args(pg_url)
    await db.execute("CREATE ROLE plain_owner LOGIN PASSWORD 'plain-owner'")
    await db.execute("CREATE DATABASE plain OWNER plain_owner")
    try:
        monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg:///plain")
        monkeypatch.setenv("PGHOST", args["host"])
        monkeypatch.setenv("PGPORT", str(args["port"]))
        monkeypatch.setenv("PGUSER", "plain_owner")
        monkeypatch.setenv("PGPASSWORD", "plain-owner")
        monkeypatch.setenv("JWT_ISSUER", "http://unused.test")
        monkeypatch.setenv("JWKS_URL", "http://unused.test")
        for _ in range(2):
            await seed_module._main(reset=True, members=5)
        conn = await connect(
            database="plain", user="plain_owner", password="plain-owner"
        )
        assert await snapshot_names(conn) == {"snap_base"}
        fresh = await dump(conn)
        await conn.execute("DELETE FROM payments")
        await snapshots.restore(conn, "base")
        assert await dump(conn) == fresh
        await conn.close()
    finally:
        await db.execute("DROP DATABASE IF EXISTS plain WITH (FORCE)")
        await db.execute("DROP ROLE plain_owner")


async def test_startup_without_create_on_the_database_only_warns(
    db, connect, pg_url, monkeypatch, capsys
):
    """Rights on `public` were enough before snapshots existed, and still are."""
    await db.execute("CREATE ROLE plain_user LOGIN PASSWORD 'plain-user'")
    await db.execute("CREATE DATABASE plain")
    url = make_url(pg_url).set(
        username="plain_user", password="plain-user", database="plain"
    )
    try:
        owner = await connect(database="plain")
        await owner.execute("GRANT ALL ON SCHEMA public TO plain_user")
        monkeypatch.setenv("DATABASE_URL", url.render_as_string(hide_password=False))
        monkeypatch.setenv("JWT_ISSUER", "http://unused.test")
        monkeypatch.setenv("JWKS_URL", "http://unused.test")
        for _ in range(2):
            await seed_module._main(reset=True, members=5)
        assert await owner.fetchval("SELECT count(*) FROM members") == 6
        assert await snapshot_names(owner) == set()
        out, err = capsys.readouterr()
        assert (out + err).count("snapshots are unavailable") == 2
        assert "plain-user" not in out + err
        await owner.close()
    finally:
        await db.execute("DROP DATABASE IF EXISTS plain WITH (FORCE)")
        await db.execute("DROP ROLE plain_user")


async def test_restore_gives_up_when_blocked(db, connect):
    await db.execute(POSTCODE.format("ZZ1 1ZZ"))
    await db.execute("SELECT nextval('claim_id_seq')")
    before = await dump(db)
    blocker = await connect()
    async with blocker.transaction():
        await blocker.execute("LOCK TABLE members IN ACCESS SHARE MODE")
        async with asyncio.timeout(6):
            with pytest.raises(asyncpg.LockNotAvailableError):
                await snapshots.restore(db, "base")
    assert await dump(db) == before
    await snapshots.restore(db, "base")


def test_name_pattern_is_the_documented_one():
    assert snapshots.NAME_PATTERN == r"^[a-z0-9][a-z0-9_-]{0,39}$"
    assert re.fullmatch(snapshots.NAME_PATTERN, "case-1_a")
