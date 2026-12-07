import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from config import settings
from auth import close_auth
from adapters import close_all, CapabilityNotSupported
from internal_auth import (
    REQUEST_ID_HEADER, RequestContextMiddleware, validate_startup,
)
from logging_setup import setup_logging
from registry_service import agent_registry
from registry_store import RegistryStoreError
from api import meta, chat, responses, agent_proxy, admin, techdocs_admin

# Одна строка JSON на событие в stdout: её читает Promtail (deploy/logging).
setup_logging()

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Поднять хранилище реестра и загрузить состояние в память до того, как
    # validate_startup начнёт проверять enabled-агентов по internal-токенам.
    await agent_registry.startup()
    validate_startup()

    if settings.auth_mode == "dev_header":
        logger.warning(
            "auth_mode=dev_header — доверенный X-User-Id без проверки JWT. "
            "Только для локальной разработки и тестов, НЕ для прода.")
    yield
    await agent_registry.aclose()
    await close_all()
    await techdocs_admin.aclose()
    await close_auth()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None,
              openapi_url=None)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=[REQUEST_ID_HEADER],
)

app.add_middleware(RequestContextMiddleware)


app.include_router(meta.router)
app.include_router(chat.router)
app.include_router(responses.router)
app.include_router(agent_proxy.router)
app.include_router(admin.router)
app.include_router(techdocs_admin.router)


_ERROR_TYPES = {
    400: "invalid_request_error",
    401: "authentication_error",
    403: "permission_error",
    404: "not_found_error",
    409: "invalid_request_error",
    413: "invalid_request_error",
    415: "invalid_request_error",
    422: "invalid_request_error",
}


_VALIDATION_STATUS = 400

_LOC_PREFIXES = {"body", "query", "path", "header", "cookie"}


def _param_from_loc(loc) -> str | None:
    """('body', 'messages', 0, 'role') -> 'messages.0.role'"""
    parts = [str(p) for p in loc if p not in _LOC_PREFIXES]
    return ".".join(parts) or None


def _error_body(status_code: int, message: str, param: str | None = None) -> dict:
    return {"error": {
        "message": message,
        "type": _ERROR_TYPES.get(status_code, "server_error"),
        "param": param,
        "code": None,
    }}


@app.exception_handler(StarletteHTTPException)
async def _http_exception_handler(request: Request, exc: StarletteHTTPException):
    return JSONResponse(
        status_code=exc.status_code,
        content=_error_body(exc.status_code, str(exc.detail)),
    )


@app.exception_handler(RequestValidationError)
async def _validation_exception_handler(request: Request, exc: RequestValidationError):
    first = exc.errors()[0] if exc.errors() else {}
    message = first.get("msg", "Некорректный запрос")
    param = _param_from_loc(first.get("loc", ()))
    return JSONResponse(
        status_code=_VALIDATION_STATUS,
        content=_error_body(_VALIDATION_STATUS, message, param),
    )


@app.exception_handler(CapabilityNotSupported)
async def _capability_handler(request: Request, exc: CapabilityNotSupported):
    return JSONResponse(
        status_code=404,
        content=_error_body(
            404, f"Агент {exc.agent_id} не поддерживает '{exc.capability}'"),
    )


@app.exception_handler(RegistryStoreError)
async def _registry_store_handler(request: Request, exc: RegistryStoreError):
    return JSONResponse(
        status_code=503,
        content=_error_body(503, str(exc)),
    )


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "main:app",
        host=settings.host,
        port=settings.port,
        reload=settings.env == "dev",
        timeout_keep_alive=settings.timeout_keep_alive,
        # log_config=None — не даём uvicorn перетереть наш JSON-логгер;
        # access_log у нас свой (internal_auth), без дубля.
        log_config=None,
        access_log=False,
    )
