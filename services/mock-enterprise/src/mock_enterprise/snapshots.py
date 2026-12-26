"""Save and restore the insurer's tables, for tests that need an exact reset.

Each snapshot is a schema, ``snap_<name>``, holding a copy of every insurer table
and the position of every sequence. Nothing here reads or writes any other schema
or any table in ``public`` that isn't the insurer's.
"""

import base64
import hashlib
import hmac
import re
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass

import asyncpg
from sqlalchemy.ext.asyncio import AsyncEngine

from mock_enterprise.models import Base

BASE = "base"
READER_ROLE = "insurer_reader"
FIXTURE_ROLE = "insurer_fixture"
NAME_PATTERN = r"^[a-z0-9][a-z0-9_-]{0,39}$"
FIXTURE_TIMEOUT = 60  # seconds

_PREFIX = "snap_"
_SEQUENCES = "_sequences"  # also marks a schema as one of ours
_TABLES = [table.name for table in Base.metadata.sorted_tables]
_LOCK_KEY = 0x696E7375726572  # "insurer"
_LOCK_WAIT = "5s"
_SQL_ERRORS = (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError)


class UnknownSnapshot(LookupError):
    """No snapshot has that name."""


class FixtureError(ValueError):
    """The fixture SQL failed. The message is the database's own."""


class StateUnknown(RuntimeError):
    """A failure couldn't be undone. Reset before using the database again."""


@dataclass
class _Restore:
    """A transaction that has emptied the insurer's tables and holds their locks."""

    conn: asyncpg.Connection
    xid: str
    savepoint: str  # new each time, so fixture SQL can't go back to it
    sequences: list[tuple[str, int, bool]]  # as they were before it


@asynccontextmanager
async def driver_connection(engine: AsyncEngine) -> AsyncIterator[asyncpg.Connection]:
    """The asyncpg connection under an engine, so both read the URL the same way."""
    async with engine.connect() as conn:
        yield (await conn.get_raw_connection()).driver_connection


@asynccontextmanager
async def exclusive(
    conn: asyncpg.Connection, *, wait: str = _LOCK_WAIT
) -> AsyncIterator[None]:
    """Take turns with every other snapshot operation and with the reseed.

    The lock belongs to the session, not to a transaction. A REPEATABLE READ
    transaction that waited for it would read the data as it was before the wait,
    and a fixture spans two connections. The same session may nest it.
    """
    async with conn.transaction():
        await _set_lock_timeout(conn, wait)
        await conn.execute("SELECT pg_advisory_lock($1)", _LOCK_KEY)
    try:
        yield
    finally:
        if not conn.is_closed():
            await conn.execute("SELECT pg_advisory_unlock($1)", _LOCK_KEY)


async def save(conn: asyncpg.Connection, name: str) -> None:
    """Copy the current state under ``name``, replacing an earlier copy."""
    schema = _schema(name)
    async with exclusive(conn), conn.transaction(isolation="repeatable_read"):
        await _set_lock_timeout(conn)
        if name in await _names(conn):
            await conn.execute(f"DROP SCHEMA {schema} CASCADE")
        await conn.execute(f"CREATE SCHEMA {schema}")
        for table in _TABLES:
            await conn.execute(f"CREATE TABLE {schema}.{table} AS TABLE public.{table}")
        await conn.execute(
            f"CREATE TABLE {schema}.{_SEQUENCES} "
            "(name text PRIMARY KEY, last_value bigint NOT NULL, "
            "is_called boolean NOT NULL)"
        )
        await conn.executemany(
            f"INSERT INTO {schema}.{_SEQUENCES} VALUES ($1, $2, $3)",
            await _read_sequences(conn),
        )


async def restore(conn: asyncpg.Connection, name: str) -> None:
    """Put back the state saved under ``name``. Raises UnknownSnapshot."""
    _schema(name)
    async with exclusive(conn):
        if name not in await _names(conn):
            raise UnknownSnapshot(name)
        restoring = await _begin(conn)
        try:
            await _copy_back(conn, name)
            await conn.execute("COMMIT")
        except BaseException as exc:
            if not await _undo(restoring) and isinstance(exc, Exception):
                raise StateUnknown("the restore was cut off") from exc
            raise


async def save_fresh_base(conn: asyncpg.Connection) -> None:
    """Drop every snapshot, since none may fit the new seed, then save ``base``."""
    async with exclusive(conn):
        # One transaction each, so many snapshots can't use up the lock table.
        for name in await _names(conn):
            await conn.execute(f"DROP SCHEMA {_schema(name)} CASCADE")
        await save(conn, BASE)


async def ensure_roles(
    conn: asyncpg.Connection, *, reader_password: str, fixture_password: str
) -> None:
    """Create or update the read-only login and the login that runs fixtures."""
    # A reseed holds the lock for longer than a snapshot does.
    async with exclusive(conn, wait="60s"), conn.transaction():
        for role, password in (
            (READER_ROLE, reader_password),
            (FIXTURE_ROLE, fixture_password),
        ):
            if not await conn.fetchval(
                "SELECT EXISTS (SELECT FROM pg_roles WHERE rolname = $1)", role
            ):
                await conn.execute(f"CREATE ROLE {role} LOGIN")
            await _reset_login(conn, role, password)
        tables = [
            f"public.{t}"
            for t in _TABLES
            if await conn.fetchval("SELECT to_regclass($1)", f"public.{t}")
        ]
        sequences = [f"public.{s}" for s in await _sequence_names(conn)]
        rights = "SELECT, INSERT, UPDATE, DELETE, TRUNCATE"
        for role, on_tables, on_sequences in (
            (READER_ROLE, "SELECT", "SELECT"),
            (FIXTURE_ROLE, rights, "USAGE, SELECT, UPDATE"),
        ):
            await conn.execute(f"GRANT USAGE ON SCHEMA public TO {role}")
            for kind, granted, existing in (
                ("TABLES", on_tables, tables),
                ("SEQUENCES", on_sequences, sequences),
            ):
                # The default covers the tables a reseed drops and creates again.
                await conn.execute(
                    f"ALTER DEFAULT PRIVILEGES IN SCHEMA public "
                    f"GRANT {granted} ON {kind} TO {role}"
                )
                if existing:
                    await conn.execute(
                        f"GRANT {granted} ON {kind[:-1]} {', '.join(existing)} "
                        f"TO {role}"
                    )


async def refresh_fixture_login(conn: asyncpg.Connection, password: str) -> None:
    """Undo what earlier fixture SQL did to its own login. Call before connecting."""
    async with exclusive(conn), conn.transaction():
        await _reset_login(conn, FIXTURE_ROLE, password)


async def load_fixture(
    admin_conn: asyncpg.Connection, fixture_conn: asyncpg.Connection, sql: str
) -> None:
    """Restore ``base``, then run ``sql`` as the fixture login, as one change.

    An error undoes both. When that isn't possible, because the SQL ended the
    transaction or the connection is gone, the database goes back to ``base``.
    """
    async with exclusive(admin_conn):
        if BASE not in await _names(admin_conn):
            raise UnknownSnapshot(BASE)
        # Each reseed creates the schema again, without the grant.
        base = _schema(BASE)
        await admin_conn.execute(
            f"GRANT USAGE ON SCHEMA {base} TO {FIXTURE_ROLE};"
            f"GRANT SELECT ON ALL TABLES IN SCHEMA {base} TO {FIXTURE_ROLE}"
        )
        pid = fixture_conn.get_server_pid()
        restoring = await _begin(fixture_conn)
        error = failure = None
        try:
            await _copy_back(fixture_conn, BASE)
            await fixture_conn.execute("SET LOCAL search_path TO public")
            error = await _run(fixture_conn, sql)
            if error is None and await _transaction_id(fixture_conn) == restoring.xid:
                await fixture_conn.execute("COMMIT")
                return
        except BaseException as exc:  # noqa: BLE001  # raised again below
            failure = exc

        undone = await _undo(restoring)
        if not undone:
            await _return_to_base(admin_conn, fixture_conn, pid)
        if failure is not None:
            raise failure
        if undone and error is not None:
            raise FixtureError(error)
        reason = (
            "fixture SQL must not end its transaction (COMMIT or ROLLBACK) or its "
            "connection; the database is back at base"
        )
        raise FixtureError(f"{reason}: {error}" if error else reason)


async def _return_to_base(
    admin_conn: asyncpg.Connection, fixture_conn: asyncpg.Connection, pid: int
) -> None:
    """Free the fixture's locks, ending its backend if need be, then restore."""
    try:
        try:
            await fixture_conn.execute("ROLLBACK", timeout=5)
        except _SQL_ERRORS:
            fixture_conn.terminate()
            await admin_conn.execute("SELECT pg_terminate_backend($1, 5000)", pid)
        await restore(admin_conn, BASE)
    except Exception as exc:
        raise StateUnknown("the fixture couldn't be undone") from exc


async def _reset_login(conn: asyncpg.Connection, role: str, password: str) -> None:
    """Set the password and drop any setting the login gave itself."""
    database = await conn.fetchval("SELECT quote_ident(current_database())")
    await conn.execute(f"ALTER ROLE {role} RESET ALL")
    await conn.execute(f"ALTER ROLE {role} IN DATABASE {database} RESET ALL")
    await conn.execute(
        f"ALTER ROLE {role} LOGIN PASSWORD '{_scram_verifier(password)}'"
    )


async def _run(conn: asyncpg.Connection, sql: str) -> str | None:
    """Run the fixture's SQL. Returns the error message, or None."""
    try:
        await conn.execute(sql, timeout=FIXTURE_TIMEOUT)
    except TimeoutError:
        return f"fixture SQL took longer than {FIXTURE_TIMEOUT} seconds"
    except _SQL_ERRORS as exc:
        return str(exc) or type(exc).__name__
    return None


async def _transaction_id(conn: asyncpg.Connection) -> str:
    return await conn.fetchval(
        "SELECT pg_catalog.pg_current_xact_id()::text", timeout=5
    )


async def _begin(conn: asyncpg.Connection) -> _Restore:
    """Start a restore: empty the tables, which locks them. Changes nothing if it fails.

    The caller must end it, with COMMIT or ``_undo``.
    """
    savepoint = f"before_changes_{secrets.token_hex(16)}"
    try:
        await conn.execute("BEGIN")
        await _set_lock_timeout(conn)
        # No CASCADE: another project's table that refers to ours stops this instead.
        await conn.execute(f"TRUNCATE {', '.join(f'public.{t}' for t in _TABLES)}")
        # Read under the locks, so an ID committed while this waited is counted.
        restoring = _Restore(
            conn,
            await _transaction_id(conn),
            savepoint,
            await _read_sequences(conn),
        )
        await conn.execute(f"SAVEPOINT {savepoint}")
    except BaseException:
        with suppress(*_SQL_ERRORS):
            await conn.execute("ROLLBACK", timeout=5)
        raise
    return restoring


async def _undo(restoring: _Restore) -> bool:
    """Undo a restore and all that followed. False if its transaction is over."""
    conn = restoring.conn
    try:
        # A failed transaction answers nothing until it is rolled back.
        await conn.execute(f"ROLLBACK TO SAVEPOINT {restoring.savepoint}", timeout=5)
        if await _transaction_id(conn) != restoring.xid:
            return False
        # A rollback doesn't undo setval or nextval. The locks are still held here.
        await _set_sequences(conn, restoring.sequences)
        await conn.execute("ROLLBACK", timeout=5)
    except _SQL_ERRORS:
        return False
    return True


async def _copy_back(conn: asyncpg.Connection, name: str) -> None:
    """Fill the emptied tables from a snapshot and set the sequences."""
    schema = _schema(name)
    for table in _TABLES:
        await conn.execute(f"INSERT INTO public.{table} SELECT * FROM {schema}.{table}")
    saved = await conn.fetch(
        f"SELECT name, last_value, is_called FROM {schema}.{_SEQUENCES}"
    )
    await _set_sequences(conn, [tuple(row) for row in saved])


async def _names(conn: asyncpg.Connection) -> list[str]:
    """Names of the snapshots that exist."""
    rows = await conn.fetch(
        "SELECT n.nspname FROM pg_namespace n JOIN pg_class c "
        "ON c.relnamespace = n.oid AND c.relname = $1 ORDER BY 1",
        _SEQUENCES,
    )
    names = [r[0].removeprefix(_PREFIX) for r in rows if r[0].startswith(_PREFIX)]
    return [name for name in names if re.fullmatch(NAME_PATTERN, name)]


async def _sequence_names(conn: asyncpg.Connection) -> list[str]:
    """The insurer's own sequences: those in the models and those behind columns."""
    rows = await conn.fetch(
        "SELECT DISTINCT s.relname FROM pg_class s "
        "LEFT JOIN pg_depend d ON d.classid = 'pg_class'::regclass "
        "AND d.objid = s.oid AND d.refclassid = 'pg_class'::regclass "
        "AND d.deptype IN ('a', 'i') "
        "LEFT JOIN pg_class t ON t.oid = d.refobjid "
        "WHERE s.relkind = 'S' AND s.relnamespace = 'public'::regnamespace "
        "AND (s.relname = ANY($1) OR t.relname = ANY($2)) ORDER BY 1",
        list(Base.metadata._sequences),
        _TABLES,
    )
    return [row[0] for row in rows]


async def _read_sequences(conn: asyncpg.Connection) -> list[tuple[str, int, bool]]:
    state = []
    for name in await _sequence_names(conn):
        row = await conn.fetchrow(f"SELECT last_value, is_called FROM public.{name}")
        state.append((name, row["last_value"], row["is_called"]))
    return state


async def _set_sequences(
    conn: asyncpg.Connection, state: list[tuple[str, int, bool]]
) -> None:
    for name, last_value, is_called in state:
        await conn.execute(
            "SELECT setval($1::text::regclass, $2, $3)",
            f"public.{name}",
            last_value,
            is_called,
        )


async def _set_lock_timeout(conn: asyncpg.Connection, wait: str = _LOCK_WAIT) -> None:
    await conn.execute(f"SET LOCAL lock_timeout = '{wait}'")


def _schema(name: str) -> str:
    """The quoted schema name. A checked name is safe to put in a statement."""
    if not re.fullmatch(NAME_PATTERN, name) or name.endswith("\n"):
        raise ValueError(f"snapshot name must match {NAME_PATTERN}")
    return f'"{_PREFIX}{name}"'


def _scram_verifier(password: str) -> str:
    """The form Postgres stores, so its log can never show the password itself."""
    salt, rounds = secrets.token_bytes(16), 4096
    salted = hashlib.pbkdf2_hmac("sha256", password.encode("ascii"), salt, rounds)
    client = hashlib.sha256(hmac.digest(salted, b"Client Key", "sha256")).digest()
    server = hmac.digest(salted, b"Server Key", "sha256")
    salt64, client64, server64 = (
        base64.b64encode(part).decode() for part in (salt, client, server)
    )
    return f"SCRAM-SHA-256${rounds}:{salt64}${client64}:{server64}"
