"""Единый формат логов: одна строка JSON на событие.

Зачем JSON, а не текст: логи собираются Promtail -> Loki, где искать нужно по
полям (`request_id`, `agent_id`, `status`, `duration_ms`), а не регулярками по
сообщению. Человекочитаемый `message` остаётся, но не является источником
данных для запросов.

Контракт записи (его же используют агенты):

    ts          ISO-8601 UTC, миллисекунды, суффикс Z
    level       debug | info | warning | error | critical
    service     master | epoz | chat | ...
    env         dev | prod
    logger      имя python-логгера
    event       тип события: http.request | upstream.request | route.decision | ...
    message     короткое описание для человека
    request_id  сквозной id запроса (X-Request-Id)
    user_id     проверенный sub пользователя
    agent_id    агент, к которому относится событие

Плюс поля конкретного события. `None`-поля не пишутся: пустые значения в Loki
не нужны, а `agent_id` у служебных событий отсутствует честно.

Секреты не попадают в лог: чувствительные ключи `extra` редактируются, а
Bearer/токен-подобные значения в тексте маскируются.
"""

from __future__ import annotations

import json
import logging
import re
import sys
from datetime import datetime, timezone

from config import settings

SERVICE = "master"

_STANDARD_ATTRS = frozenset({
    "name", "msg", "args", "levelname", "levelno", "pathname", "filename",
    "module", "exc_info", "exc_text", "stack_info", "lineno", "funcName",
    "created", "msecs", "relativeCreated", "thread", "threadName",
    "processName", "process", "taskName", "message", "asctime",
})


_SENSITIVE_KEYS = frozenset({
    "token", "authorization", "x-internal-token", "x-master-assertion",
    "password", "secret", "api_key", "cookie", "set-cookie",
})

_SECRET_PATTERNS = (
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+"),
    re.compile(r"(?i)(x-internal-token\s*[:=]\s*)\S+"),
    re.compile(r"(?i)((?:token|secret|password|api[_-]?key)\s*[:=]\s*)\S+"),
)

_MAX_EXC_CHARS = 8000


def _iso(created: float) -> str:
    return (datetime.fromtimestamp(created, tz=timezone.utc)
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z"))


def _redact_text(text: str) -> str:
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub(r"\1[redacted]", text)
    return text


def _jsonable(value: object) -> object:
    """Привести значение extra к JSON-совместимому виду."""

    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return [_jsonable(item) for item in sorted(value, key=str)]
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    return str(value)


class JsonFormatter(logging.Formatter):
    """Форматтер: базовые поля + всё, что передано через `extra`."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "ts": _iso(record.created),
            "level": record.levelname.lower(),
            "service": getattr(record, "service", SERVICE),
            "env": getattr(record, "env", settings.env),
            "logger": record.name,
            "message": _redact_text(record.getMessage()),
        }

        for key, value in record.__dict__.items():
            if key in _STANDARD_ATTRS or key in ("service", "env"):
                continue
            if key.startswith("_"):
                continue
            if key.lower() in _SENSITIVE_KEYS:
                value = "[redacted]"
            elif isinstance(value, str):
                value = _redact_text(value)
            payload[key] = _jsonable(value)

        if record.exc_info:
            exc_type, exc, _ = record.exc_info
            payload["error"] = {
                "type": exc_type.__name__ if exc_type else "Exception",
                "message": _redact_text(str(exc))[:1000] if exc else "",
            }
            if record.exc_text is None:
                record.exc_text = self.formatException(record.exc_info)
            payload["exc"] = _redact_text(record.exc_text)[:_MAX_EXC_CHARS]

        payload = {key: value for key, value in payload.items()
                   if value is not None}
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


class ContextFilter(logging.Filter):
    """Подставить request-scoped поля в каждую запись.
    contextvars заполняются middleware (`request_id`), auth-зависимостью
    (`user_id`) и выбором агента (`agent_id`). Явно переданное через `extra`
    значение не перетирается.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            from internal_auth import (
                current_agent_id, current_request_id, current_user_id,
            )
        except Exception:
            return True

        for field, getter in (
            ("request_id", current_request_id),
            ("user_id", current_user_id),
            ("agent_id", current_agent_id),
        ):
            if getattr(record, field, None) is None:
                value = getter()
                if value is not None:
                    setattr(record, field, value)
        return True


_NOISY_LOGGERS = {
    "httpx": logging.WARNING,
    "httpcore": logging.WARNING,
    "urllib3": logging.WARNING,
    "asyncio": logging.WARNING,
    "python_multipart": logging.WARNING,
}


def setup_logging(service: str = SERVICE) -> None:
    """Настроить корневой логгер на JSON в stdout. Идемпотентно.

    stdout, а не файл: процесс запускается через `nohup ... &` и
    перенаправляет вывод в `TIDI_LOG_DIR/<service>.log`; файл и его ротация —
    забота запуска, а формат — забота приложения.
    """
    global SERVICE
    SERVICE = service

    root = logging.getLogger()
    for handler in list(root.handlers):
        root.removeHandler(handler)

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    handler.addFilter(ContextFilter())
    root.addHandler(handler)
    root.setLevel(getattr(logging, settings.log_level, logging.WARNING))

    for name, level in _NOISY_LOGGERS.items():
        logging.getLogger(name).setLevel(level)

    access = logging.getLogger("uvicorn.access")
    access.disabled = True
    access.propagate = False
