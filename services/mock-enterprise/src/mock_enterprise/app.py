import asyncio
import json

import jwt
from fastapi import FastAPI, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from sqlalchemy.ext.asyncio import async_sessionmaker
from toolgate_idp import IdpConfig

from mock_enterprise.db import make_engine, make_sessionmaker
from mock_enterprise.routes_claims import router as claims_router
from mock_enterprise.routes_read import router as read_router
from mock_enterprise.routes_servicing import router as servicing_router
from mock_enterprise.routes_write import router as write_router
from mock_enterprise.settings import Settings


async def _refuse_invalid(request: Request, exc: RequestValidationError) -> Response:
    """FastAPI's own 422, which can't be sent if the input has a lone surrogate.

    The answer repeats the input, so then it is sent as ASCII, with escapes.
    """
    try:
        return await request_validation_exception_handler(request, exc)
    except UnicodeEncodeError:
        detail = json.dumps({"detail": jsonable_encoder(exc.errors())})
        return Response(detail, status_code=422, media_type="application/json")


def create_app(
    settings: Settings,
    *,
    jwk_client: jwt.PyJWKClient | None = None,
    sessionmaker: async_sessionmaker | None = None,
) -> FastAPI:
    app = FastAPI(title="Toolgate mock enterprise API")
    app.state.settings = settings
    # Built once; invalid config (unknown mode, bad prefix) fails at startup.
    app.state.idp_cfg = IdpConfig(
        mode=settings.idp,
        issuer=settings.jwt_issuer,
        audience=settings.jwt_audience,
        require_invoke_scope=False,
        scope_prefix=settings.scope_prefix,
    )
    app.state.jwk_client = jwk_client or jwt.PyJWKClient(
        settings.jwks_url, cache_keys=True
    )
    app.state.sessionmaker = sessionmaker or make_sessionmaker(
        make_engine(settings.database_url)
    )
    # At most two PDFs are read at once: each can take 512 MB for ten seconds.
    app.state.pdf_reads = asyncio.Semaphore(2)
    app.add_exception_handler(RequestValidationError, _refuse_invalid)
    app.include_router(read_router)
    app.include_router(write_router)
    app.include_router(servicing_router)
    app.include_router(claims_router)
    return app


def main() -> None:
    import uvicorn

    uvicorn.run(
        create_app(Settings()),  # type: ignore[call-arg]  # values come from env
        host="0.0.0.0",
        port=8000,
    )


if __name__ == "__main__":
    main()
