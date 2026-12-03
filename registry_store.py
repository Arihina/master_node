from __future__ import annotations

import json
import logging
import re
from typing import Protocol

from starlette.concurrency import run_in_threadpool

import registry
from registry import AgentInfo, RegistryFileError

logger = logging.getLogger(__name__)


class RegistryStoreError(Exception):
    """Хранилище реестра недоступно или отдало нечитаемое состояние."""


class RegistryStore(Protocol):
    """Контракт хранилища определений агентов.

    Хранилище — только durable-слой. В памяти master держит актуальный
    снапшот (`registry.AGENTS`) и векторный индекс роутинга; на каждый
    запрос хранилище не читается. `load`/`save` используются только на
    старте, при мутациях через админский API и при `reload`/`import`.
    """

    async def startup(self) -> None:
        """Подключиться, поднять схему, засеять при необходимости."""

    async def load(self) -> dict[str, AgentInfo]:
        """Прочитать всё состояние."""

    async def save(self, new_state: dict[str, AgentInfo]) -> None:
        """Атомарно заменить всё состояние."""

    async def close(self) -> None:
        """Освободить ресурсы."""

    def describe(self) -> str:
        """Человекочитаемый источник без секретов (для /admin/registry)."""


class YamlRegistryStore:
    """Текущее поведение: источник истины — agents.yaml.

    `startup` пуст, потому что для yaml загрузка уже произошла синхронно на
    импорте `registry.py` (иначе STUB-тесты, которые не гоняют lifespan,
    остались бы с пустым реестром).
    """

    def __init__(self, path=None):
        self._path = path or registry.AGENTS_FILE

    async def startup(self) -> None:
        return None

    async def load(self) -> dict[str, AgentInfo]:
        return await run_in_threadpool(registry.read_file, self._path)

    async def save(self, new_state: dict[str, AgentInfo]) -> None:
        await run_in_threadpool(registry.write_file, new_state, self._path)

    async def close(self) -> None:
        return None

    def describe(self) -> str:
        return str(self._path)


class PostgresRegistryStore:
    """Источник истины — таблица `agents` в PostgreSQL.

    Одна строка на агента; состояние заменяется целиком в одной транзакции —
    ровно так, как раньше атомарно перезаписывался весь файл. Оптимистичной
    блокировки и LISTEN/NOTIFY здесь намеренно нет: один инстанс master,
    конкурентность внутри процесса закрыта `asyncio.Lock`.
    """

    _SCHEMA = """
    CREATE TABLE IF NOT EXISTS agents (
        id             text PRIMARY KEY,
        name           text NOT NULL,
        url            text NOT NULL DEFAULT '',
        description    text NOT NULL DEFAULT '',
        transport      text NOT NULL DEFAULT 'contract',
        config         jsonb NOT NULL DEFAULT '{}'::jsonb,
        enabled        boolean NOT NULL DEFAULT true,
        capabilities   text[] NOT NULL DEFAULT '{chat}',
        routable       boolean NOT NULL DEFAULT true,
        contract_forms text[] NOT NULL DEFAULT '{chat_completions}',
        model_prefix   text
    );
    """

    _SELECT = "SELECT * FROM agents"
    _INSERT = """
        INSERT INTO agents
            (id, name, url, description, transport, config, enabled,
             capabilities, routable, contract_forms, model_prefix)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
    """

    def __init__(self, dsn: str):
        self._dsn = dsn
        self._pool = None

    async def startup(self) -> None:
        if self._pool is not None:
            return

        import asyncpg  # лениво: yaml-бэкенд и STUB-тесты его не требуют

        try:
            self._pool = await asyncpg.create_pool(
                self._dsn, min_size=1, max_size=1, init=self._init_conn)
        except Exception as e:
            raise RegistryStoreError(f"PostgreSQL недоступен: {e}") from e

        try:
            await self._ensure_schema()
            await self._seed_if_empty()
        except Exception as e:
            await self.close()
            raise RegistryStoreError(
                f"инициализация реестра в PostgreSQL не удалась: {e}") from e

    @staticmethod
    async def _init_conn(conn) -> None:
        await conn.set_type_codec(
            "jsonb", encoder=json.dumps, decoder=json.loads,
            schema="pg_catalog")

    async def _ensure_schema(self) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(self._SCHEMA)

    async def _seed_if_empty(self) -> None:
        """Первый старт на пустой БД — засеять из agents.yaml (bootstrap).

        Дальше файл в работе не участвует; для «файл → БД» на живом сервисе
        есть POST /admin/registry/import.
        """
        async with self._pool.acquire() as conn:
            count = await conn.fetchval("SELECT count(*) FROM agents")
            if count:
                return

        seed = await run_in_threadpool(registry.read_file)
        await self.save(seed)
        logger.info("Реестр засеян в PostgreSQL из %s: %d агент(ов)",
                    registry.AGENTS_FILE, len(seed))

    async def load(self) -> dict[str, AgentInfo]:
        if self._pool is None:
            raise RegistryStoreError("PostgreSQL-хранилище не инициализировано")
        try:
            async with self._pool.acquire() as conn:
                rows = await conn.fetch(self._SELECT)
        except Exception as e:
            raise RegistryStoreError(
                f"чтение реестра из PostgreSQL: {e}") from e

        try:
            return registry.parse_agents([self._to_item(r) for r in rows])
        except RegistryFileError as e:
            raise RegistryStoreError(
                f"некорректные данные реестра в PostgreSQL: {e}") from e

    async def save(self, new_state: dict[str, AgentInfo]) -> None:
        if self._pool is None:
            raise RegistryStoreError("PostgreSQL-хранилище не инициализировано")
        rows = [self._to_row(a) for a in new_state.values()]
        try:
            async with self._pool.acquire() as conn:
                async with conn.transaction():
                    await conn.execute("DELETE FROM agents")
                    if rows:
                        await conn.executemany(self._INSERT, rows)
        except Exception as e:
            raise RegistryStoreError(
                f"запись реестра в PostgreSQL: {e}") from e

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    def describe(self) -> str:
        # Убрать user:password из DSN, чтобы секреты не утекли в /admin/registry.
        return re.sub(r"://[^@/]+@", "://***:***@", self._dsn)

    @staticmethod
    def _to_row(agent: AgentInfo) -> tuple:
        return (
            agent.id, agent.name, agent.url, agent.description,
            agent.transport, agent.config, agent.enabled,
            sorted(agent.capabilities), agent.routable,
            sorted(agent.contract_forms), agent.model_prefix,
        )

    @staticmethod
    def _to_item(row) -> dict:
        return {
            "id": row["id"],
            "name": row["name"],
            "url": row["url"],
            "description": row["description"],
            "transport": row["transport"],
            "config": row["config"],
            "enabled": row["enabled"],
            "capabilities": set(row["capabilities"]),
            "routable": row["routable"],
            "contract_forms": set(row["contract_forms"]),
            "model_prefix": row["model_prefix"],
        }


def build_store() -> RegistryStore:
    from config import settings

    if settings.registry_backend == "postgres":
        if not settings.registry_db_dsn:
            raise RegistryStoreError(
                "REGISTRY_BACKEND=postgres, но REGISTRY_DB_DSN не задан")
        return PostgresRegistryStore(settings.registry_db_dsn)
    return YamlRegistryStore()
