"""Admin service for test harnesses: load fixtures, save snapshots, reset.

It can rewrite the whole insurer, so the agent under test must never reach it.
Every request except the health check needs the ``X-Admin-Token`` header.
"""

import hmac
import re
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated

import asyncpg
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import AfterValidator, BaseModel, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from mock_enterprise import snapshots

PORT = 8010
_NO_BASE = (
    "base doesn't exist: mock-api hasn't finished seeding, or its database login "
    "can't create schemas (see its log)"
)
HEADER = "X-Admin-Token"


class AdminSettings(BaseSettings):
    # hide_input_in_errors keeps a bad token or password out of the startup error.
    model_config = SettingsConfigDict(hide_input_in_errors=True)

    database_url: str = Field(repr=False)
    admin_token: SecretStr = Field(min_length=16)
    reader_db_password: SecretStr = Field(min_length=1)

    @field_validator("admin_token", "reader_db_password")
    @classmethod
    def _plain_ascii(cls, value: SecretStr) -> SecretStr:
        if not re.fullmatch(r"[\x21-\x7e]*", value.get_secret_value()):
            raise ValueError("use only printable ASCII characters, without spaces")
        return value


def _not_base(name: str) -> str:
    if name == snapshots.BASE:
        raise ValueError("base is the seeded state and can't be replaced")
    return name


Name = Annotated[str, Field(pattern=snapshots.NAME_PATTERN)]
NewName = Annotated[Name, AfterValidator(_not_base)]


class FixtureIn(BaseModel):
    name: NewName
    sql: str


class SnapshotIn(BaseModel):
    name: NewName


class ResetIn(BaseModel):
    name: Name


def create_admin_app(settings: AdminSettings) -> FastAPI:
    fixture_password = secrets.token_urlsafe(32)  # new at each start, never stored
    url = make_url(settings.database_url)
    # A connection per request: none is left holding a lock or a changed setting.
    owner = create_async_engine(url, poolclass=NullPool)
    fixture = create_async_engine(
        url.set(username=snapshots.FIXTURE_ROLE, password=fixture_password),
        poolclass=NullPool,
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        async with snapshots.driver_connection(owner) as conn:
            await snapshots.ensure_roles(
                conn,
                reader_password=settings.reader_db_password.get_secret_value(),
                fixture_password=fixture_password,
            )
        yield
        await owner.dispose()
        await fixture.dispose()

    app = FastAPI(
        title="Insurer admin",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    _require_token(app, settings.admin_token.get_secret_value().encode())
    _answer_errors(app)
    _add_routes(app, owner, fixture, fixture_password)
    return app


def _require_token(app: FastAPI, token: bytes) -> None:
    # Middleware, so a request without the token is refused before its body is read.
    @app.middleware("http")
    async def check(request: Request, call_next):
        given = request.headers.get(HEADER, "").encode("latin-1")
        if request.url.path != "/healthz" and not hmac.compare_digest(given, token):
            return JSONResponse({"detail": f"missing or wrong {HEADER}"}, 401)
        return await call_next(request)


def _answer_errors(app: FastAPI) -> None:
    @app.exception_handler(asyncpg.LockNotAvailableError)
    @app.exception_handler(asyncpg.DeadlockDetectedError)
    async def busy(_: Request, __: Exception):
        return JSONResponse({"detail": "the database is busy; try again"}, 503)

    @app.exception_handler(snapshots.UnknownSnapshot)
    async def unknown_snapshot(_: Request, exc: Exception):
        if exc.args == (snapshots.BASE,):
            return JSONResponse({"detail": _NO_BASE}, 503)
        return JSONResponse({"detail": "no snapshot has that name"}, 404)

    @app.exception_handler(snapshots.StateUnknown)
    async def state_unknown(_: Request, exc: Exception):
        detail = f"{exc}; the state is unknown, so reset before going on"
        return JSONResponse({"detail": detail}, 503)


def _add_routes(
    app: FastAPI, owner: AsyncEngine, fixture: AsyncEngine, fixture_password: str
) -> None:
    @app.get("/healthz")
    async def healthz():
        return {"status": "ok"}

    @app.post("/admin/fixtures")
    async def load_fixture(body: FixtureIn):
        async with (
            snapshots.driver_connection(owner) as conn,
            snapshots.exclusive(conn),
        ):
            await snapshots.refresh_fixture_login(conn, fixture_password)
            async with snapshots.driver_connection(fixture) as fixture_conn:
                try:
                    await snapshots.load_fixture(conn, fixture_conn, body.sql)
                except snapshots.FixtureError as exc:
                    raise HTTPException(400, str(exc)) from None
        return {"name": body.name}

    @app.post("/admin/snapshot")
    async def save(body: SnapshotIn):
        async with snapshots.driver_connection(owner) as conn:
            await snapshots.save(conn, body.name)
        return {"name": body.name}

    @app.post("/admin/reset")
    async def reset(body: ResetIn):
        async with snapshots.driver_connection(owner) as conn:
            await snapshots.restore(conn, body.name)
        return {"name": body.name}


def main() -> None:
    import uvicorn

    uvicorn.run(
        create_admin_app(AdminSettings()),  # type: ignore[call-arg]  # from env
        host="0.0.0.0",
        port=PORT,
    )


if __name__ == "__main__":
    main()
