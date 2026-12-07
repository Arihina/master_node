# Логирование: один формат, одна точка сбора

Контракт логов реализован во всех прикладных сервисах: master и шесть
агентов пишут одинаковые JSON-строки в stdout, Promtail собирает их в Loki,
Grafana показывает в одном окне. У `rag_ingestion` покрыты оба процесса — API
и RQ-воркер (фоновая задача тоже попадает в логи, со своим `job_id`).

## Зачем

До перехода на единый формат логи были текстовыми и разными у каждого
сервиса: у мастера — access-строка с `request_id`, у `epoz` — своя с
`agent_id`, у части агентов конфигурации логирования не было вовсе. Найти
«что произошло с запросом» можно было только `grep` по нескольким файлам, а
решение роутера и исход вызова агента не логировались вообще.

Цель: одна запись — одно событие; одна точка поиска; цепочка master → агент
склеивается по `request_id`; срез по агенту — по `agent_id`; фоновая задача —
по `job_id`.

## Схема записи

Одна строка — один JSON-объект (JSON Lines). Формат общий для мастера и
агентов.

| Поле | Обяз. | Смысл |
|---|---|---|
| `ts` | да | ISO-8601 UTC, миллисекунды, суффикс `Z` |
| `level` | да | `debug`/`info`/`warning`/`error`/`critical` |
| `service` | да | `master`, `epoz`, `chat`, `tech_rag`, `document_chat`, `agentic_rag`, `rag_ingestion` |
| `env` | да | `dev`/`prod` |
| `logger` | да | имя python-логгера |
| `event` | да | тип события (см. ниже) |
| `message` | да | короткое описание для человека |
| `request_id` | если есть | сквозной `X-Request-Id` |
| `user_id` | если есть | проверенный `sub` пользователя |
| `agent_id` | если есть | агент, к которому относится событие |
| `job_id` | если есть | id фоновой RQ-задачи (`rag_ingestion`) |

Поля события добавляются сверху: `status`, `duration_ms`, `bytes_out`,
`layer`, `score`, `error_kind`, ... `None`-поля не пишутся.

В Loki `service`, `agent_id`, `level`, `event` — labels (низкая кардинальность),
остальное — поля строки. `request_id` и `job_id` **не** labels: иначе
кардинальность растёт с каждым запросом/задачей.

Пример:

```json
{"ts":"2026-12-04T12:00:00.123Z","level":"info","service":"master",
 "logger":"master.upstream","message":"upstream finished",
 "event":"upstream.request","agent_id":"epoz","method":"POST",
 "path":"/v1/chat/completions","status":200,"stream":true,
 "headers_ms":120.4,"ttfb_ms":130.2,"duration_ms":812.4,
 "bytes_out":12345,"chunks":57,"outcome":"ok",
 "request_id":"6f1c…","user_id":"…"}
```

## События

| `event` | Где | Поля |
|---|---|---|
| `http.request` | master + все агенты | `method`, `path` (id нормализованы в `{id}`), `status`, `duration_ms`, `bytes_out`, `user_id`, `agent_id` |
| `upstream.request` | master | `agent_id`, `method`, `path`, `status`, `stream`, `headers_ms`, `ttfb_ms`, `duration_ms`, `bytes_out`, `chunks`, `outcome` (`ok`/`error`/`cancelled`) |
| `upstream.error` | master | `agent_id`, `phase` (`connect`/`stream`/`close`), `error_kind` (`timeout`/`connect`/`transport`), `detail` |
| `route.decision` | master | `layer` (`explicit`/`explicit_prefix`/`rule`/`embedding`/`llm`/`fallback`/`only`/`cached`/`alphabetical`), `chosen`, `candidates`, `score`, `gap`, `reason`, `llm_error` |
| `job.started` | rag_ingestion (RQ) | `job_id`, `func`, `request_id` |
| `job.finished` | rag_ingestion (RQ) | `job_id`, `func`, `status=success`, `duration_ms` |
| `job.failed` | rag_ingestion (RQ) | `job_id`, `func`, `status=failed`, `duration_ms` |
| `registry.update`, `auth.*` | master | как раньше, но структурно |

`ttfb_ms` (time to first byte) важнее `duration_ms` для чата: у SSE полная
длительность — это весь стрим, а пользователь ждёт первый токен.

## Что не логируем

- `X-Internal-Token`, `X-Master-Assertion`, `Authorization`, `Cookie`;
- тела запросов/ответов и тексты сообщений (по умолчанию);
- дампы настроек и секретов.

Форматтер дополнительно редактирует ключи `token`/`authorization`/`password`/
`secret`/`api_key` и маскирует `Bearer …` в тексте. Это страховка, а не
разрешение логировать тела. `user_id` — uuid `sub`; если для площадки это
чувствительно, хэшируйте до записи.

## Стек сбора: кто за что отвечает

- **Promtail** — агент сбора. Читает `*.log` из `TIDI_LOG_DIR`, разбирает
  JSON, проставляет labels (`project`, `service`, `agent_id`, `level`,
  `event`) и отправляет в Loki. `service` берётся из поля записи, а не из
  имени файла. Сам ничего не хранит и не показывает.
- **Loki** — хранилище логов, «как Prometheus, но для строк». Индексирует
  labels, а не весь текст; поэтому дёшев и хранит 30 дней. Умеет LogQL:
  фильтры по полям, `unwrap` чисел, `rate`/`quantile_over_time`.
- **Grafana** — единственный UI: поиск по логам, дашборд по агентам,
  графики. Ходит в Loki как в datasource.

Разница коротко: Promtail — доставка, Loki — хранение и запросы, Grafana —
отображение. Альтернатива «ELK» (Elasticsearch/Kibana) для семи сервисов
избыточна: дороже по RAM/диску и не даёт ничего, чего не даёт Loki.

## Запуск

```bash
cd deploy/logging
cp .env.example .env          # задайте GRAFANA_ADMIN_PASSWORD
docker compose up -d          # только upstream-образы, без сборки
docker compose ps
```

Конфиги копирует в volume одноразовый контейнер `config`. После правки
`loki-config.yml`, `promtail-config.yml` или дашборда:

```bash
docker compose up -d --force-recreate config
docker compose up -d
```

Порты по умолчанию:

| Сервис | Хост | Контейнер | Доступ |
|---|---|---|---|
| Grafana | `0.0.0.0:3013` | 3000 | с других машин, логин обязателен |
| Loki | `127.0.0.1:3101` | 3100 | только локально; Grafana ходит по docker-сети |

`LOKI_BIND=0.0.0.0` откроет API Loki всем в сети — у него нет
аутентификации. Правильнее оставить loopback и смотреть логи через Grafana
(она проксирует запросы к Loki).

Grafana: `http://<host>:3013`, дашборд **TIDI / агенты и логи** в папке TIDI.

## Проверка, что цепочка собирается

```bash
# 1. Запрос с известным request_id
curl -s -o /dev/null -D - \
  -H "Authorization: Bearer $TOKEN" -H "X-Request-Id: test-123" \
  -H "Content-Type: application/json" \
  -d '{"model":"epoz","messages":[{"role":"user","content":"привет"}]}' \
  http://127.0.0.1:8111/v1/chat/completions

# 2. В Grafana Explore:
#    {project="tidi"} | json | request_id="test-123"
```

По одному `request_id` должны найтись:

- мастер: `route.decision`, `upstream.request`, `http.request`;
- агент: `http.request` (тот же `request_id` пришёл заголовком);
- если запрос запустил ингестию — `job.started`/`job.finished` воркера с тем
  же `request_id` и своим `job_id`.

Для фоновой задачи, запущенной не из HTTP-запроса, ищите по `job_id`.

Полезные запросы:

```logql
# все ошибки агентов за час
{project="tidi", event="upstream.request"} | json | status=~"[45].."

# деградация конкретного агента
{project="tidi"} | json | agent_id="epoz" | duration_ms > 5000

# почему роутер ушёл в fallback
{project="tidi", event="route.decision"} | json | layer="fallback"

# обрывы соединения
{project="tidi", event="upstream.error"} | json

# фоновая задача ингестии
{project="tidi", service="rag_ingestion"} | json | job_id="<rq_job_id>"
```

## Как устроено у сервисов

### Master

- `logging_setup.py` — JSON-форматтер, редакция секретов, `setup_logging()`.
- `internal_auth.RequestContextMiddleware` — `request_id` из `X-Request-Id`
  (или uuid), access-лог `event="http.request"`, `bytes_out`, нормализация
  пути; middleware самая внешняя, поэтому 401 тоже логируется.
- `adapters/contract_http.py` — `event="upstream.request"`/`upstream.error`,
  `headers_ms`, `ttfb_ms`, байты, чанки, `outcome`.
- `routing/router_service.py` + `api/resolve.py` — `event="route.decision"`.
- `main.py` — `setup_logging()` на импорте; `uvicorn.run(...,
  log_config=None, access_log=False)`, чтобы uvicorn не дублировал access-лог
  и не писал текст.

### Агенты

В каждом агенте (`epoz`, `slave_chat`, `tech_rag`, `document_agent`,
`agentic_rag`, `rag_ingestion_service`) лежит копия `logging_setup.py` и
`log_context.py`; в `main.py` вызывается
`setup_logging(service="<agent_id>", ...)`. Access-middleware агента пишет
`event="http.request"` с тем же набором полей, `user_id` появляется после
проверки `X-User-Id`, `agent_id` — собственный. `uvicorn` настроен так же:
`log_config=None`, `access_log=False`.

`service` каждого агента совпадает с `id` в реестре мастера:

| Репозиторий | `service` |
|---|---|
| `epoz` | `epoz` |
| `slave_chat` | `chat` |
| `tech_rag` | `tech_rag` |
| `document_agent` | `document_chat` |
| `agentic_rag` | `agentic_rag` |
| `rag_ingestion_service` | `rag_ingestion` |

### RQ-воркер (`rag_ingestion`)

Воркер — отдельный процесс и не импортирует `app.main`, поэтому логирование
настраивается в `app/worker.py` при импорте класса:

```bash
rq worker --worker-class app.worker.LoggingWorker \
  --url "$INGEST_REDIS_URL" ingest maintenance
```

`LoggingWorker`:

- в `bootstrap` снимает текстовые handler'ы RQ с `rq.worker`/`rq.job` —
  остаётся только общий JSON;
- в `prepare_job_execution` кладёт в контекст `job_id` = `job.id` и
  `request_id`/`user_id` из `job.meta`;
- пишет `job.started`/`job.finished`/`job.failed` с `job_id`, `func`,
  `status`, `duration_ms`.

При постановке задачи API кладёт `request_id`/`user_id` в `job.meta`
(хелпер `request_meta()` в `app/tasks/conn.py`), поэтому воркер склеивается с
HTTP-запросом, который его запустил. Дочерние задачи наследуют `request_id`
родителя.

## Почему файл, а не прямой push

Приложение не знает про файлы: оно пишет JSON в stdout, а запуск направляет
stdout в `TIDI_LOG_DIR/<name>.log` (по умолчанию `deploy/logging/logs`).
Promtail читает этот каталог.

Почему не прямой push из приложения в Loki: Loki стал бы зависимостью в пути
логирования (блокирующий HTTP в event loop, потеря логов при падении до
flush, у Loki нет аутентификации). Файл переживает падение Loki и не требует
сетевого кода в сервисе. Прямой push оправдан только там, где нет файловой
системы/рантайма, и только через очередь и батчи.

## Эксплуатация

- **Ротация**: `deploy/logging/logrotate.d/tidi` — 14 дней, `copytruncate`
  (процесс держит файл открытым). Актуально для `TIDI_LOG_DIR=/var/log/tidi`
  на сервере; для локального `./logs` системная ротация не обязательна.
- **Retention**: 30 дней в Loki (`limits_config.retention_period` и
  `compactor`), меняются вместе.
- **Диск**: `docker volume ls` / `docker system df -v`; при переполнении
  уменьшайте retention, а не чистите volume вручную.
- **Рестарт сервиса** после изменения кода логирования:
  `nohup python main.py >> "$TIDI_LOG_DIR/<service>.log" 2>&1 &`; воркер —
  `nohup rq worker --worker-class app.worker.LoggingWorker ... >> ... 2>&1 &`.
- **uvicorn**: `access_log=False`, `log_config=None` — иначе его текстовые
  строки попадут в тот же файл и сломают разбор.
- **Шум**: `httpx`/`httpcore` принудительно WARNING в `logging_setup.py`.

## Дальше

Алерты Grafana, переход на Grafana Alloy при контейнеризации и вынос общего
пакета логирования — в [plan.md](plan.md), раздел «Наблюдаемость».
