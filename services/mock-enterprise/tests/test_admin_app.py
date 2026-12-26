"""The admin service over HTTP, against a real Postgres."""

import asyncio
import logging

import asyncpg
import httpx
import pytest
import pytest_asyncio
from mock_enterprise import snapshots
from mock_enterprise.admin_app import AdminSettings, create_admin_app
from mock_enterprise.seed import seed
from pydantic import ValidationError
from sqlalchemy.engine import make_url

TOKEN = "an-admin-token-for-tests"
READER_PASSWORD = "a-reader-password-for-tests"
HEADERS = {"X-Admin-Token": TOKEN}
POSTCODE = "UPDATE members SET postcode = '{}' WHERE member_id = 'M-900001'"
READ = "SELECT postcode FROM members WHERE member_id = 'M-900001'"
CALLS = [
    ("/admin/fixtures", {"name": "mine", "sql": "SELECT 1"}),
    ("/admin/snapshot", {"name": "mine"}),
    ("/admin/reset", {"name": "base"}),
]


@pytest_asyncio.fixture
async def db(pg_url, session):
    await seed(session, members=10)
    url = make_url(pg_url).set(drivername="postgresql")
    conn = await asyncpg.connect(url.render_as_string(hide_password=False))
    await snapshots.save_fresh_base(conn)
    yield conn
    await conn.close()


@pytest_asyncio.fixture
async def admin(pg_url, db):
    app = create_admin_app(
        AdminSettings(
            database_url=pg_url,
            admin_token=TOKEN,
            reader_db_password=READER_PASSWORD,
        )
    )
    transport = httpx.ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url="http://test") as client,
    ):
        yield client


@pytest.mark.parametrize(("path", "body"), CALLS)
@pytest.mark.parametrize("token", [None, "", "wrong", TOKEN + "x", b"\xff\xfe"])
async def test_missing_or_wrong_token_gets_401(admin, db, path, body, token):
    headers = {} if token is None else {"X-Admin-Token": token}
    await db.execute(POSTCODE.format("ZZ1 1ZZ"))
    response = await admin.post(path, json=body, headers=headers)
    assert response.status_code == 401
    assert await db.fetchval(READ) == "ZZ1 1ZZ"
    malformed = await admin.post(path, content=b"{", headers=headers)
    assert malformed.status_code == 401


async def test_healthz_needs_no_token_and_nothing_else_is_open(admin):
    assert (await admin.get("/healthz")).status_code == 200
    for path in ("/", "/docs", "/openapi.json", "/healthz/"):
        assert (await admin.get(path)).status_code == 401


@pytest.mark.parametrize("path", ["/admin/fixtures", "/admin/snapshot"])
async def test_base_is_not_accepted_as_a_name(admin, path):
    body = {"name": "base", "sql": "SELECT 1"}
    assert (await admin.post(path, json=body, headers=HEADERS)).status_code == 422


@pytest.mark.parametrize(("path", "body"), CALLS)
@pytest.mark.parametrize("name", ["", "Upper", "-a", "a b", "a" * 41, "a\n"])
async def test_a_malformed_name_gets_422(admin, path, body, name):
    response = await admin.post(path, json={**body, "name": name}, headers=HEADERS)
    assert response.status_code == 422


async def test_an_unknown_name_gets_404(admin):
    response = await admin.post(
        "/admin/reset", json={"name": "never-saved"}, headers=HEADERS
    )
    assert response.status_code == 404


async def test_bad_sql_gets_400_with_the_databases_message(admin, db):
    await db.execute(POSTCODE.format("ZZ1 1ZZ"))
    response = await admin.post(
        "/admin/fixtures",
        json={"name": "mine", "sql": "INSERT INTO no_such_table VALUES (1)"},
        headers=HEADERS,
    )
    assert response.status_code == 400
    assert 'relation "no_such_table" does not exist' in response.json()["detail"]
    assert await db.fetchval(READ) == "ZZ1 1ZZ"


async def test_sql_that_commits_and_drops_its_connection_gets_400(admin, db):
    seeded = await db.fetchval(READ)
    sql = f"{POSTCODE.format('ZZ1 1ZZ')}; COMMIT; "
    response = await admin.post(
        "/admin/fixtures",
        json={
            "name": "mine",
            "sql": sql + "SELECT pg_terminate_backend(pg_backend_pid())",
        },
        headers=HEADERS,
    )
    assert response.status_code == 400
    assert "COMMIT" in response.json()["detail"]
    assert await db.fetchval(READ) == seeded


async def test_a_blocked_restore_gets_503(admin, db):
    async with db.transaction():
        await db.execute("LOCK TABLE members IN ACCESS SHARE MODE")
        response = await admin.post(
            "/admin/reset", json={"name": "base"}, headers=HEADERS
        )
    assert response.status_code == 503


@pytest.mark.parametrize(
    "change",
    [
        "ALTER ROLE insurer_fixture PASSWORD 'changed-by-a-fixture'",
        "ALTER ROLE insurer_fixture SET default_transaction_read_only = on",
        (
            "ALTER ROLE insurer_fixture IN DATABASE {db} "
            "SET default_transaction_read_only = on"
        ),
    ],
)
async def test_a_fixture_cannot_break_the_next_one(admin, pg_url, change):
    changed = POSTCODE.format("ZZ1 1ZZ")
    for sql in (change.format(db=make_url(pg_url).database), changed):
        response = await admin.post(
            "/admin/fixtures", json={"name": "mine", "sql": sql}, headers=HEADERS
        )
        assert response.status_code == 200, response.text


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/admin/fixtures", {"name": "mine", "sql": "SELECT 1"}),
        ("/admin/reset", {"name": "base"}),
    ],
)
async def test_a_missing_base_gets_503_with_the_reasons(admin, db, path, body):
    await db.execute("DROP SCHEMA snap_base CASCADE")
    response = await admin.post(path, json=body, headers=HEADERS)
    assert response.status_code == 503
    detail = response.json()["detail"]
    assert "base doesn't exist" in detail
    assert "seeding" in detail and "create schemas" in detail


async def test_a_failed_return_to_base_says_a_reset_is_needed(admin, db):
    sql = f"{POSTCODE.format('ZZ1 1ZZ')}; COMMIT; SELECT pg_sleep(2)"
    call = asyncio.create_task(
        admin.post("/admin/fixtures", json={"name": "a", "sql": sql}, headers=HEADERS)
    )
    await asyncio.sleep(1)
    async with db.transaction():
        await db.execute("LOCK TABLE members IN ACCESS SHARE MODE")
        response = await call
    assert response.status_code == 503
    detail = response.json()["detail"]
    assert "unknown" in detail and "reset" in detail
    body = {"name": "base"}
    reset = await admin.post("/admin/reset", json=body, headers=HEADERS)
    assert reset.status_code == 200
    assert await db.fetchval(READ) != "ZZ1 1ZZ"


async def test_fixture_snapshot_change_reset(admin, db):
    async def post(path, **body):
        response = await admin.post(path, json=body, headers=HEADERS)
        assert response.status_code == 200, response.text
        assert response.json() == {"name": body["name"]}

    await post("/admin/fixtures", name="case-1", sql=POSTCODE.format("ZZ1 1ZZ"))
    await post("/admin/snapshot", name="case-1")
    await db.execute(POSTCODE.format("ZZ2 2ZZ"))
    await post("/admin/reset", name="case-1")
    assert await db.fetchval(READ) == "ZZ1 1ZZ"
    await post("/admin/reset", name="base")
    assert await db.fetchval(READ) not in {"ZZ1 1ZZ", "ZZ2 2ZZ"}


@pytest.mark.parametrize(
    "bad",
    [
        {"admin_token": "fifteen-chars-x"},
        {"admin_token": "sixteen-or-more-\u00e9"},
        {"reader_db_password": ""},
        {"reader_db_password": "not-ascii-\u00e9"},
    ],
)
def test_bad_settings_refuse_to_start_without_showing_the_value(bad):
    good = {
        "database_url": "postgresql+asyncpg:///x",
        "admin_token": TOKEN,
        "reader_db_password": READER_PASSWORD,
    }
    assert TOKEN not in repr(AdminSettings(**good))
    with pytest.raises(ValidationError) as err:
        AdminSettings(**{**good, **bad})
    (value,) = bad.values()
    assert not value or value not in str(err.value)


async def test_no_response_or_log_line_contains_a_secret(pg_url, db, caplog, capfd):
    caplog.set_level(logging.DEBUG)
    app = create_admin_app(
        AdminSettings(
            database_url=pg_url, admin_token=TOKEN, reader_db_password=READER_PASSWORD
        )
    )
    bodies = []
    transport = httpx.ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url="http://test") as client,
    ):
        for path, body in [
            *CALLS,
            ("/admin/reset", {"name": "never-saved"}),
            ("/admin/reset", {"name": "BAD"}),
            ("/admin/fixtures", {"name": "mine", "sql": "SELECT nope"}),
        ]:
            for headers in (HEADERS, {}):
                response = await client.post(path, json=body, headers=headers)
                bodies.append(response.text + repr(response.headers))
    out, err = capfd.readouterr()
    everything = "\n".join([*bodies, caplog.text, out, err])
    assert TOKEN not in everything
    assert READER_PASSWORD not in everything
