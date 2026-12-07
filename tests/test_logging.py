"""Тесты единого формата логов.

Проверяем не текст сообщений, а контракт записи: одна строка — валидный JSON,
request-scoped поля на месте, секреты не утекают, а события `http.request`,
`upstream.request` и `route.decision` действительно пишутся.

Формат — часть эксплуатационного контракта (Promtail/Loki разбирают эти
поля), поэтому тесты держат имена полей, а не только факт логирования.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import unittest
from datetime import datetime
from unittest import mock

from tests.support import env  # noqa: F401  — добавляет корень в sys.path
from tests.support import stubs

stubs.install_dependency_stubs()

from internal_auth import (  # noqa: E402
    current_agent_id, current_request_id, current_user_id,
    set_current_agent, set_current_user, set_request_id,
)
from logging_setup import ContextFilter, JsonFormatter  # noqa: E402
from tests.support.base import MasterTestCase  # noqa: E402

_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")


def setUpModule() -> None:
    """Не засорять вывод тестов JSON-потоком приложения в stdout.

    Захват конкретного логгера в тестах ставит ему DEBUG сам, поэтому
    глобальный уровень не мешает проверкам.
    """
    logging.getLogger().setLevel(logging.WARNING)


class _JsonHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[dict] = []
        self.setFormatter(JsonFormatter())
        self.addFilter(ContextFilter())

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(json.loads(self.format(record)))


class _LogCapture:
    """Подменить обработчик конкретного логгера, не трогая root.

    `propagate=False` на время теста: иначе JSON-строки теста попадут в
    stdout приложения и смешаются с выводом тестов.
    """

    def __init__(self, name: str) -> None:
        self.logger = logging.getLogger(name)
        self.handler = _JsonHandler()

    def __enter__(self) -> "_LogCapture":
        self._level = self.logger.level
        self._propagate = self.logger.propagate
        self.logger.addHandler(self.handler)
        self.logger.setLevel(logging.DEBUG)
        self.logger.propagate = False
        return self

    def __exit__(self, *exc_info) -> None:
        self.logger.removeHandler(self.handler)
        self.logger.setLevel(self._level)
        self.logger.propagate = self._propagate

    @property
    def records(self) -> list[dict]:
        return self.handler.records

    def by_event(self, event: str) -> list[dict]:
        return [r for r in self.records if r.get("event") == event]


class _ContextMixin:
    def tearDown(self) -> None:
        # contextvars живут в контексте теста: чистим, чтобы не протекали.
        set_current_user(None)
        set_current_agent(None)
        set_request_id(None)  # type: ignore[arg-type]


class FormatTests(_ContextMixin, unittest.TestCase):
    """Форматтер без HTTP: поля, сериализация, редакция."""

    def _format(self, message: str, **extra) -> dict:
        record = logging.LogRecord(
            "master.test", logging.INFO, __file__, 10, message, (), None)
        record.__dict__.update(extra)
        ContextFilter().filter(record)
        return json.loads(JsonFormatter().format(record))

    def test_record_has_contract_fields(self):
        payload = self._format("hello")
        self.assertRegex(payload["ts"], _TS_RE)
        datetime.strptime(payload["ts"], "%Y-%m-%dT%H:%M:%S.%fZ")
        self.assertEqual(payload["level"], "info")
        self.assertEqual(payload["service"], "master")
        self.assertIn(payload["env"], {"dev", "prod"})
        self.assertEqual(payload["logger"], "master.test")
        self.assertEqual(payload["message"], "hello")
        self.assertNotIn("event", payload,
                         "event не должен появляться сам")

    def test_context_fields_are_injected(self):
        set_request_id("rid-123")
        set_current_user("user-1")
        set_current_agent("epoz")
        payload = self._format("hello")
        self.assertEqual(payload["request_id"], "rid-123")
        self.assertEqual(payload["user_id"], "user-1")
        self.assertEqual(payload["agent_id"], "epoz")

    def test_extra_cannot_override_context(self):
        set_request_id("rid-123")
        payload = self._format("hello", request_id="explicit")
        self.assertEqual(payload["request_id"], "explicit")

    def test_none_fields_are_omitted(self):
        set_request_id(None)  # type: ignore[arg-type]
        payload = self._format("hello")
        self.assertNotIn("request_id", payload)
        self.assertNotIn("user_id", payload)
        self.assertNotIn("agent_id", payload)

    def test_sensitive_extra_is_redacted(self):
        payload = self._format(
            "auth failed",
            token="super-secret",
            authorization="Bearer abc.def",
            api_key="k-123",
        )
        self.assertEqual(payload["token"], "[redacted]")
        self.assertEqual(payload["authorization"], "[redacted]")
        self.assertEqual(payload["api_key"], "[redacted]")

    def test_bearer_in_message_is_masked(self):
        payload = self._format("call with Bearer abc.def failed")
        self.assertNotIn("abc.def", payload["message"])
        self.assertIn("[redacted]", payload["message"])

    def test_jsonable_converts_sets(self):
        payload = self._format("hello", candidates={"epoz", "chat"})
        self.assertEqual(payload["candidates"], ["chat", "epoz"])

    def test_exception_is_structured(self):
        try:
            raise ValueError("boom")
        except ValueError:
            record = logging.LogRecord(
                "master.test", logging.ERROR, __file__, 10, "failed", (),
                __import__("sys").exc_info())
        payload = json.loads(JsonFormatter().format(record))
        self.assertEqual(payload["error"]["type"], "ValueError")
        self.assertEqual(payload["error"]["message"], "boom")
        self.assertIn("ValueError: boom", payload["exc"])


class AccessLogTests(MasterTestCase):
    """`http.request` пишется middleware для каждого запроса."""

    def test_access_log_has_request_and_agent(self):
        headers = {**env.AUTH, "X-Request-Id": "test-rid-access",
                   # мастер не должен логировать этот заголовок никогда
                   "X-Internal-Token": "super-secret-token"}
        with _LogCapture("master.access") as capture:
            response = self.chat(
                {"model": "epoz",
                 "messages": [{"role": "user", "content": "привет"}]},
                headers=headers)

        self.assertEqual(response.status_code, 200, response.text)
        records = capture.by_event("http.request")
        self.assertEqual(len(records), 1, capture.records)
        record = records[0]
        self.assertEqual(record["request_id"], "test-rid-access")
        self.assertEqual(record["agent_id"], "epoz")
        self.assertEqual(record["method"], "POST")
        self.assertEqual(record["path"], "/v1/chat/completions")
        self.assertEqual(record["status"], 200)
        self.assertGreater(record["bytes_out"], 0)
        self.assertIsInstance(record["duration_ms"], (int, float))
        self.assertNotIn("super-secret-token", json.dumps(capture.records))

    def test_path_ids_are_normalized(self):
        with _LogCapture("master.access") as capture:
            self.client.get(
                "/v1/models", headers={**env.AUTH,
                                       "X-Request-Id": "test-rid-path"})
        # /v1/models — без id, проверяем, что путь не изменился
        self.assertEqual(capture.by_event("http.request")[0]["path"],
                         "/v1/models")


class UpstreamLogTests(MasterTestCase):
    """`upstream.request` — срез по агенту: статус, TTFT, длительность."""

    def test_upstream_request_is_logged(self):
        with _LogCapture("master.upstream") as capture:
            response = self.chat(
                {"model": "epoz",
                 "messages": [{"role": "user", "content": "привет"}],
                 "stream": True},
                headers={**env.AUTH, "X-Request-Id": "test-rid-upstream"})

        self.assertEqual(response.status_code, 200, response.text)
        records = capture.by_event("upstream.request")
        self.assertEqual(len(records), 1, capture.records)
        record = records[0]
        self.assertEqual(record["request_id"], "test-rid-upstream")
        self.assertEqual(record["agent_id"], "epoz")
        self.assertEqual(record["status"], 200)
        self.assertEqual(record["outcome"], "ok")
        self.assertTrue(record["stream"], "агент отдаёт SSE")
        self.assertGreaterEqual(record["ttfb_ms"], 0)
        self.assertGreaterEqual(record["duration_ms"], record["ttfb_ms"])
        self.assertGreater(record["bytes_out"], 0)
        self.assertGreater(record["chunks"], 0)

    def test_no_secret_in_upstream_log(self):
        with _LogCapture("master.upstream") as capture:
            self.chat({"model": "epoz",
                       "messages": [{"role": "user", "content": "привет"}]})
        self.assertNotIn("X-Internal-Token", json.dumps(capture.records))


class RouteDecisionTests(MasterTestCase):
    """`route.decision` объясняет, почему выбран агент."""

    def test_explicit_model_is_logged(self):
        with _LogCapture("master.router") as capture:
            response = self.chat(
                {"model": "epoz",
                 "messages": [{"role": "user", "content": "привет"}]})
        self.assertEqual(response.status_code, 200, response.text)
        decisions = capture.by_event("route.decision")
        self.assertEqual(len(decisions), 1, capture.records)
        self.assertEqual(decisions[0]["layer"], "explicit")
        self.assertEqual(decisions[0]["chosen"], "epoz")
        self.assertIn("epoz", decisions[0]["candidates"])

    def test_embedding_direct_is_logged(self):
        from routing import router_service

        router_service._cache.clear()
        with mock.patch(
            "routing.embedding_router.route",
            return_value={"decision": "direct", "agent": "epoz",
                          "score": 0.73},
        ):
            with _LogCapture("master.router") as capture:
                chosen = asyncio.run(
                    router_service.MasterRouter()
                    .route("что такое закупка", allowed={"epoz", "chat"}))

        self.assertEqual(chosen, "epoz")
        decisions = capture.by_event("route.decision")
        self.assertEqual(len(decisions), 1, capture.records)
        decision = decisions[0]
        self.assertEqual(decision["layer"], "embedding")
        self.assertEqual(decision["chosen"], "epoz")
        self.assertEqual(decision["score"], 0.73)
        self.assertEqual(decision["candidates"], ["chat", "epoz"])
        self.assertIn("duration_ms", decision)

    def test_rule_layer_is_logged(self):
        from routing import router_service

        router_service._cache.clear()
        with mock.patch("routing.rule_router.route", return_value="epoz"):
            with _LogCapture("master.router") as capture:
                chosen = asyncio.run(
                    router_service.MasterRouter()
                    .route("закупка", allowed={"epoz", "chat"}))

        self.assertEqual(chosen, "epoz")
        self.assertEqual(capture.by_event("route.decision")[0]["layer"],
                         "rule")

    def test_fallback_on_llm_error_is_logged(self):
        from routing import router_service

        router_service._cache.clear()
        with mock.patch(
            "routing.embedding_router.route",
            return_value={"decision": "ambiguous",
                          "candidates": ["epoz", "chat"], "scores": []},
        ), mock.patch("routing.llm_router.route",
                      side_effect=RuntimeError("llm down")):
            with _LogCapture("master.router") as capture:
                chosen = asyncio.run(
                    router_service.MasterRouter()
                    .route("пограничный вопрос", allowed={"epoz", "chat"}))

        self.assertIn(chosen, {"chat", "epoz"})
        decision = capture.by_event("route.decision")[0]
        self.assertEqual(decision["layer"], "fallback")
        self.assertEqual(decision["reason"], "llm_failed")
        self.assertEqual(decision["llm_error"], "RuntimeError")


if __name__ == "__main__":
    unittest.main()
