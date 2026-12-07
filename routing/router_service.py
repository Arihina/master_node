import asyncio
import logging
import time
from collections import OrderedDict

from routing import embedding_router, llm_router, rule_router
from registry import AGENTS
from registry_service import agent_registry
from config import settings

logger = logging.getLogger("master.router")


class NoRoutableAgent(Exception):
    """Не осталось ни одного агента, которому можно отдать запрос."""


def log_route_decision(
    layer: str, chosen: str, candidates: set[str],
    started: float | None = None, **fields,
) -> None:
    """Одно событие на решение роутера.

    Без него в логах видно только «запрос ушёл в epoz», но не видно почему:
    правило, эмбеддинги, LLM или fallback. `candidates` — множество, а не
    список: порядок не определён, в лог пишем отсортированным.
    """
    extra = {
        "event": "route.decision",
        "layer": layer,
        "chosen": chosen,
        "candidates": sorted(candidates),
    }
    if started is not None:
        extra["duration_ms"] = round((time.perf_counter() - started) * 1000, 1)
    for key, value in fields.items():
        if value is not None:
            extra[key] = value
    logger.info("route decision", extra=extra)


def _normalize_query(message: str) -> str:
    """Ключ кэша по тексту: регистр и повторные пробелы не должны дублироваться"""
    return " ".join((message or "").lower().split())


class _LruCache:
    """LRU-кэш финального решения роутинга."""

    def __init__(self, maxsize: int):
        self._maxsize = maxsize
        self._items: "OrderedDict[tuple, str]" = OrderedDict()

    def get(self, key):
        try:
            self._items.move_to_end(key)
            return self._items[key]
        except KeyError:
            return None

    def put(self, key, value: str) -> None:
        self._items[key] = value
        self._items.move_to_end(key)
        while len(self._items) > self._maxsize:
            self._items.popitem(last=False)

    def clear(self) -> None:
        self._items.clear()

    def __len__(self) -> int:
        return len(self._items)


_cache = _LruCache(settings.routing_cache_size)


class MasterRouter:
    async def route(self, message: str, allowed: set[str] | None = None) -> str:

        started = time.perf_counter()
        candidates = {a.id for a in AGENTS.values()
                      if a.enabled and a.routable}

        if allowed is not None:
            candidates &= allowed

        if not candidates:
            raise NoRoutableAgent()

        if len(candidates) == 1:
            chosen = next(iter(candidates))
            log_route_decision("only", chosen, candidates, started)
            return chosen

        key = (_normalize_query(message), frozenset(candidates),
               agent_registry.version)
        cached = _cache.get(key)
        if cached is not None:
            log_route_decision("cached", cached, candidates, started)
            return cached

        rule_agent = rule_router.route(message, candidates)
        if rule_agent is not None:
            _cache.put(key, rule_agent)
            log_route_decision("rule", rule_agent, candidates, started)
            return rule_agent

        chosen = await self._route_uncached(message, candidates)
        _cache.put(key, chosen)
        return chosen

    async def _route_uncached(self, message: str,
                              candidates: set[str]) -> str:
        started = time.perf_counter()
        result = await asyncio.to_thread(embedding_router.route, message,
                                         candidates)
        decision = result["decision"]
        embedding_fields = {
            "embedding_decision": decision,
            "score": (float(result["score"])
                      if result.get("score") is not None else None),
            "gap": (float(result["gap"])
                    if result.get("gap") is not None else None),
        }

        if decision == "direct":
            log_route_decision("embedding", result["agent"], candidates, started,
                          **embedding_fields)
            return result["agent"]

        if decision == "no_match":
            chosen = self._fallback(candidates)
            log_route_decision("fallback", chosen, candidates, started,
                          reason="no_match", **embedding_fields)
            return chosen

        llm_error: str | None = None
        try:
            if decision == "ambiguous":
                agent = await asyncio.wait_for(
                    asyncio.to_thread(llm_router.route, message,
                                      result["candidates"]),
                    timeout=settings.router_llm_timeout)
            else:
                shortlist = result.get("candidates") or candidates
                agent = await asyncio.wait_for(
                    asyncio.to_thread(llm_router.route, message, shortlist),
                    timeout=settings.router_llm_timeout)
        except Exception as exc:  # noqa: BLE001 — решение всё равно нужно
            llm_error = type(exc).__name__
            agent = None

        if agent in candidates:
            log_route_decision("llm", agent, candidates, started, **embedding_fields)
            return agent

        chosen = self._fallback(candidates)
        log_route_decision(
            "fallback", chosen, candidates, started,
            reason="llm_failed" if llm_error else "llm_no_choice",
            llm_error=llm_error, **embedding_fields)
        return chosen

    @staticmethod
    def _fallback(candidates: set[str]) -> str:
        if settings.fallback_agent in candidates:
            return settings.fallback_agent
        return sorted(candidates)[0]
