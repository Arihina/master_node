from __future__ import annotations

"""Публичный контур администрирования технического корпуса.

master -> /admin/techdocs/* -> ingest /admin/techdocs/* на внутреннем порту
8012. Мастер здесь только проверяет JWT и роль platform-admin (require_admin)
и пробрасывает запрос как есть с операторским токеном X-Internal-Admin-Token.

Никакой бизнес-логики загрузки/индексации в мастере нет: единственный writer
технического корпуса — ingest. Мастер не валидирует расширение/размер/квоту,
не пишет в OpenSearch и не трогает очередь — всё это контракт ingest, и его
ответы (202/400/409/413/415 и тело {"error": {...}}) идут насквозь без
пересборки.

Тело запроса передаётся потоком (request.stream()), как в contract-адаптере:
multipart-загрузка на 200 МБ не должна оседать в памяти мастера.
"""

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse

from auth import require_admin
from config import settings
from internal_auth import (
    REQUEST_ID_HEADER, current_request_id, new_request_id,
)

router = APIRouter(
    prefix="/admin/techdocs", tags=["admin-techdocs"],
    dependencies=[Depends(require_admin)],
)

ADMIN_TOKEN_HEADER = "X-Internal-Admin-Token"

_METHODS_WITH_BODY = frozenset({"POST", "PUT", "PATCH"})

_client: httpx.AsyncClient | None = None


def _get_client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(
            timeout=settings.ingest_admin_timeout,
            limits=httpx.Limits(
                max_connections=20, max_keepalive_connections=10),
        )
    return _client


async def aclose() -> None:
    """Закрыть общий httpx-клиент при остановке master (вызывается из lifespan)."""
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None


def _upstream_url(request: Request) -> str:
    """Путь у мастера и ingest совпадает: /admin/techdocs/... (тот же префикс)."""
    url = settings.ingest_admin_url.rstrip("/") + request.url.path
    if request.url.query:
        url += "?" + request.url.query
    return url


async def _proxy(request: Request) -> StreamingResponse:
    if not settings.ingest_admin_token:
        raise HTTPException(
            503,
            "INGEST_ADMIN_TOKEN не задан в конфиге master — админский контур "
            "технического корпуса выключен.",
        )

    headers = {
        ADMIN_TOKEN_HEADER: settings.ingest_admin_token,
        REQUEST_ID_HEADER: current_request_id() or new_request_id(),
        "Accept-Encoding": "identity",
    }
    content_type = request.headers.get("content-type")
    if content_type:
        headers["Content-Type"] = content_type

    body = request.stream() if request.method in _METHODS_WITH_BODY else None

    client = _get_client()
    cm = client.stream(
        request.method, _upstream_url(request), headers=headers, content=body,
    )
    try:
        resp = await cm.__aenter__()
    except httpx.TransportError as exc:
        raise HTTPException(502, f"ingest недоступен: {exc}")

    media_type = resp.headers.get("content-type")

    async def _body():
        try:
            async for chunk in resp.aiter_raw():
                yield chunk
        finally:
            await cm.__aexit__(None, None, None)

    return StreamingResponse(_body(), status_code=resp.status_code,
                             media_type=media_type)


@router.post("/documents")
async def upload_documents(request: Request):
    return await _proxy(request)


@router.post("/imports/archive")
async def import_archive(request: Request):
    return await _proxy(request)


@router.post("/documents/from-bucket")
async def documents_from_bucket(request: Request):
    return await _proxy(request)


@router.get("/documents")
async def list_documents(request: Request):
    return await _proxy(request)


@router.delete("/documents/{document_id}")
async def delete_document(request: Request):
    return await _proxy(request)


@router.post("/reindex")
async def reindex(request: Request):
    return await _proxy(request)


@router.post("/documents/{document_id}/reindex")
async def reindex_document(request: Request):
    return await _proxy(request)


@router.post("/sync")
async def sync(request: Request):
    return await _proxy(request)


@router.patch("/config")
async def patch_config(request: Request):
    return await _proxy(request)


@router.get("/status")
async def status(request: Request):
    return await _proxy(request)
