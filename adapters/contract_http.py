from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import AsyncIterator

import httpx

from registry import AgentInfo
from config import settings
from internal_auth import (
    INTERNAL_TOKEN_HEADER, REQUEST_ID_HEADER, agent_internal_token,
    current_request_id, new_request_id,
)
from .base import AgentAdapter, ProxyResult, AgentUnavailable

#: Логи уровня запроса к агенту. Отдельный логгер, чтобы Promtail/Grafana
#: могли строить панели по одному событию `upstream.request`.
logger = logging.getLogger("master.upstream")


def _error_kind(exc: BaseException) -> str:
    """Классификация сетевой ошибки для алертов и поиска.

    Проверяем Timeout раньше Connect: ConnectTimeout наследует оба, но для
    диагностики «агент не ответил вовремя» важнее таймаут, а не connect.
    """
    if isinstance(exc, httpx.TimeoutException):
        return "timeout"
    if isinstance(exc, httpx.ConnectError):
        return "connect"
    if isinstance(exc, (httpx.ReadError, httpx.WriteError,
                        httpx.RemoteProtocolError)):
        return "transport"
    return "transport"


class ContractHTTPAdapter(AgentAdapter):
    """Для диалоговых агентов на каноническом контракте:
    /v1/chat/completions, /v1/chat/completions/{id}(/feedback|/sources),
    /v1/platform/conversations(...). Мастер не знает про эти пути ничего,
    кроме того, что они начинаются с "v1/"
    """

    def __init__(self, agent: AgentInfo):
        self.agent_id = agent.id
        self._base = agent.url
        cfg = agent.config
        self._client = httpx.AsyncClient(
            timeout=cfg.get("timeout", settings.agent_timeout),
            verify=cfg.get("verify", settings.agent_verify_tls),
            limits=httpx.Limits(
                max_connections=cfg.get(
                    "max_connections", settings.agent_max_connections),
                max_keepalive_connections=cfg.get(
                    "max_keepalive", settings.agent_max_keepalive),
            ),
        )

    async def proxy(
        self, method: str, path: str, user_id: str,
        body: bytes | AsyncIterator[bytes] | None = None,
        content_type: str | None = None,
        request_id: str | None = None,
    ) -> ProxyResult:
        started = time.perf_counter()
        url = f"{self._base}{path}"
        headers = {"X-User-Id": user_id, "Accept-Encoding": "identity"}

        # X-Request-Id нужен для корреляции master и агента.
        headers[REQUEST_ID_HEADER] = (
            request_id or current_request_id() or new_request_id())

        token = agent_internal_token(self.agent_id)
        if token:
            headers[INTERNAL_TOKEN_HEADER] = token

        if content_type:
            headers["Content-Type"] = content_type

        try:
            cm = self._client.stream(
                method, url, headers=headers,
                content=body if body is not None else None,
            )
            resp = await cm.__aenter__()
        except httpx.TransportError as e:
            logger.warning(
                "upstream unavailable",
                extra={
                    "event": "upstream.error",
                    "agent_id": self.agent_id,
                    "method": method,
                    "path": path,
                    "phase": "connect",
                    "error_kind": _error_kind(e),
                    "duration_ms": round(
                        (time.perf_counter() - started) * 1000, 1),
                    "detail": str(e)[:300],
                },
            )
            raise AgentUnavailable(self.agent_id, f"агент недоступен: {e}")

        status = resp.status_code
        upstream_content_type = resp.headers.get(
            "content-type", "application/json")
        headers_ms = (time.perf_counter() - started) * 1000
        stream = upstream_content_type.split(";", 1)[0].strip().lower() == \
            "text/event-stream"

        async def _body():
            bytes_out = 0
            chunks = 0
            first_byte_ms: float | None = None
            outcome = "ok"
            error_kind: str | None = None
            try:
                async for chunk in resp.aiter_raw():
                    if first_byte_ms is None:
                        first_byte_ms = (time.perf_counter() - started) * 1000
                    bytes_out += len(chunk)
                    chunks += 1
                    yield chunk
            except httpx.HTTPError as e:
                outcome = "error"
                error_kind = _error_kind(e)
                logger.warning(
                    "upstream stream broke",
                    extra={
                        "event": "upstream.error",
                        "agent_id": self.agent_id,
                        "method": method,
                        "path": path,
                        "phase": "stream",
                        "status": status,
                        "error_kind": error_kind,
                        "bytes_out": bytes_out,
                        "duration_ms": round(
                            (time.perf_counter() - started) * 1000, 1),
                        "detail": str(e)[:300],
                    },
                )
                err = {"error": {
                    "message": f"соединение с агентом прервано: {e}",
                    "type": "server_error", "param": None, "code": None,
                }}
                yield f"data: {json.dumps(err, ensure_ascii=False)}\n\n".encode()
            except asyncio.CancelledError:
                outcome = "cancelled"
                raise
            finally:
                try:
                    await cm.__aexit__(None, None, None)
                except Exception as exc:
                    logger.warning(
                        "upstream close failed",
                        extra={
                            "event": "upstream.error",
                            "agent_id": self.agent_id,
                            "phase": "close",
                            "error_kind": type(exc).__name__,
                            "detail": str(exc)[:300],
                        },
                    )
                duration_ms = (time.perf_counter() - started) * 1000
                extra = {
                    "event": "upstream.request",
                    "agent_id": self.agent_id,
                    "method": method,
                    "path": path,
                    "status": status,
                    "stream": stream,
                    "headers_ms": round(headers_ms, 1),
                    "ttfb_ms": (round(first_byte_ms, 1)
                                if first_byte_ms is not None else None),
                    "duration_ms": round(duration_ms, 1),
                    "bytes_out": bytes_out,
                    "chunks": chunks,
                    "outcome": outcome,
                }
                if error_kind is not None:
                    extra["error_kind"] = error_kind
                logger.info("upstream finished", extra=extra)

        return ProxyResult(status=status, content_type=upstream_content_type, body=_body())

    async def aclose(self):
        await self._client.aclose()
