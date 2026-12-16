# Схемы взаимодействия сервисов платформы

Как устроен трафик между браузером, master и агентами: кто с кем говорит,
через какой порт и с каким токеном. Для каждого агента — своя схема.

Порты и адреса — **текущие локальные** (dev/test). На сервере master слушает
`8111`, общий Postgres — `5433` (`deploy/`).
Как читать:

- `──▶` — HTTP-запрос;
- `┄▶` — «читает/пишет» во внешнее хранилище или модель;
- подписи на стрелках — заголовки авторизации.

---

## 0. Общая картина

```
 браузер / SPA (веб) ──https──▶ nginx :8013 ─┐
 мобилка              ──http──▶ nginx :8005 ─┤  Authorization: Bearer <JWT>
                                              ▼
                                     ┌── /auth/ ──▶ Keycloak :8082 ──▶ Postgres (keycloak)
                                     └── /api/  ──▶ master :8111
                     │  X-Internal-Token (per-agent) + X-User-Id
                     ├──▶ epoz            :8001
                     ├──▶ chat            :8002
                     ├──▶ tech_rag        :8004
                     ├──▶ document_chat   :8007
                     ├──▶ agentic_rag     :8020
                     └──▶ rag_ingestion   :8011  (платформенный API)
                              └─ :8012 (внутренний) ──▶ /admin, /embed, /v1/internal
```

Общие зависимости, к которым ходят несколько сервисов:

```
 Ollama :11434        — генерация (и LLM-роутер мастера)
 OpenSearch :9200     — kb-v2 (пользовательские наборы) + techdocs-v1 (техкорпус)
 Qdrant :6336         — у epoz
 MinerU :8010         — OCR/конвертация PDF у epoz и document_chat
 SeaweedFS :8333      — S3 для rag_ingestion
 Redis :6379          — очередь RQ для rag_ingestion
 docling :5002        — конвертация PDF для rag_ingestion (в dev-compose 5001)
 Postgres 5433        — по одной бд на агента
```

---

## 1. Правила, без которых схемы не читаются

1. **Публичная точка входа одна — master.** Браузер не видит агентов,
   `:8012`, OpenSearch и docling.
2. Master валидирует JWT (iss/aud/exp/sub) и **не передаёт его агенту**.
   Вместо JWT агенту уходят `X-Internal-Token` (per-agent секрет) и `X-User-Id`
   (UUID из `sub`).
3. Агент проверяет только `X-Internal-Token` и скоупит данные по `X-User-Id`.
   Ролей агент не знает — это политика master.
4. Внутренний порт `8012` не публикуется наружу. У него два разных токена:
   `X-Internal-Service-Token` (`/embed`, `/v1/internal/*`) и
   `X-Internal-Admin-Token` (`/admin/*`).
5. **Единственный writer** корпусов — `rag_ingestion`. `tech_rag` и
   `agentic_rag` только читают (OpenSearch + конфиг набора).

---

## 2. master (роутер)

Не хранит чаты и сообщения. Его работа — выбрать агента и проксировать.

```
 SPA ──JWT──▶ nginx :8013 (https) / :8005 (http) ──▶ master :8111
                          │
                          ├─ routing/embedding  ┄▶ bge-m3 (локально)
                          ├─ routing/llm        ┄▶ Ollama :11434
                          ├─ registry_service   ┄▶ agents.yaml | Postgres :5433/master_db
                          │
                          ├─ /admin/agents      (JWT + platform-admin)
                          ├─ /admin/registry    (JWT + platform-admin)
                          └─ /admin/techdocs/* ──X-Internal-Admin-Token──▶ ingest :8012
```

`model: "auto"` → каскад `rules → embedding → LLM` → `agent_id`.
`model: "<agent_id>"` — прямой выбор без роутинга.

---

## 3. epoz :8001

Диалог по ЕПоЗ с поиском по документации и вложениями.

```
 master ──X-Internal-Token + X-User-Id──▶ epoz :8001
                                          │
                                          ├─ Postgres :5433/epoz_db  ┄▶ чаты, сообщения, фидбэк
                                          ├─ Qdrant :6336/rag_docs_hybrid  ┄▶ bge-m3-векторы
                                          ├─ MinerU :8010  ┄▶ OCR вложений (PDF)
                                          └─ Ollama :11434 ┄▶ генерация (qwen3:8b)
```

`capabilities: chat, attachments`, формы `chat_completions` + `responses`.

---

## 4. chat :8002 (slave_chat)

Простой чат без RAG.

```
 master ──X-Internal-Token + X-User-Id──▶ chat :8002
                                          │
                                          ├─ Postgres :5433/chat_db ┄▶ чаты, сообщения, фидбэк
                                          └─ Ollama :11434 ┄▶ генерация
```

`capabilities: chat`, формы `chat_completions` + `responses`.

---

## 5. tech_rag :8004

RAG по общему техническому корпусу. **Read-only**: ничего не конвертирует и
не индексирует сам.

```
 master ──X-Internal-Token + X-User-Id──▶ tech_rag :8004
                                           │
                                           ├───X-Internal-Service-Token──▶ ingest :8012 /embed           
                                           ├───X-Internal-Service-Token──▶ ingest :8012 /v1/internal/rags/{TECH_RAG_ID} 
                                           │
                                           ├─ OpenSearch :9200 alias "techdocs"
                                           │     BM25 + kNN + sparse, фильтр rag_id = TECH_RAG_ID
                                           ├─ Postgres :5433/techdocs_rag_db ┄▶ чаты, сообщения, фидбэк
                                           └─ Ollama :11434 ┄▶ генерация
```

Наполнение корпуса идёт мимо tech_rag:

```
 оператор/админ-UI ──JWT(platform-admin)──▶ master /admin/techdocs/* ──▶ ingest :8012 /admin/techdocs/*
                                                                          │
                                                                          ├─ SeaweedFS :8333 ┄▶ файл
                                                                          ├─ Redis :6379     ┄▶ RQ-задача
                                                                          └─ docling :5002   ┄▶ чанки → bge-m3 → techdocs-v1
```

`capabilities: chat`, формы `chat_completions` + `responses`.

---

## 6. document_chat :8007 (document_agent)

Диалог по загруженному документу: OCR → ответ по содержимому.

```
 master ──X-Internal-Token + X-User-Id──▶ document_chat :8007
                                           │
                                           ├─ MinerU :8010 ┄▶ OCR/конвертация документа
                                           ├─ Postgres :5433/ocr_llm_db ┄▶ чаты, документы, фидбэк
                                           └─ Ollama :11434 ┄▶ генерация
```

`capabilities: attachments, chat`, формы `chat_completions` + `responses`.

---

## 7. agentic_rag :8020

Агентный RAG по **пользовательским** наборам. Не участвует в авто-роутинге
(`routable: false`), вызывается явно моделью с префиксом `rag/`.

```
 master ──X-Internal-Token + X-User-Id──▶ agentic_rag :8020
                                           │
                                           ├─ ingest :8012 /embed            ──X-Internal-Service-Token──▶
                                           ├─ ingest :8012 /v1/internal/rags/{rag_id} ─────────────────────▶
                                           ├─ OpenSearch :9200 kb-v2 (наборы пользователя)
                                           ├─ Postgres :5433/agentic_rag ┄▶ наборы, чаты
                                           └─ Ollama :11434 ┄▶ rewriter / multi-query / eval / answer
```

`capabilities: chat`, только форма `responses`, `model_prefix: rag`.

---

## 8. rag_ingestion :8011 / :8012

Единственный сервис, который пишет корпуса. Два порта — два контура.

```
 master ──X-Internal-Token(master) + X-User-Id──▶ ingest :8011  /v1/platform/*
                                                   │  пользовательские наборы (kind=user, kb-v2)
                                                   │
 tech_rag / agentic_rag / воркер ──X-Internal-Service-Token──▶ ingest :8012 /embed, /v1/internal/*
 оператор / master /admin/techdocs ──X-Internal-Admin-Token──▶ ingest :8012 /admin/techdocs/*
                                                   │
                                                   ├─ Postgres :5433/rag_ingest
                                                   ├─ Redis :6379   ┄▶ очередь RQ
                                                   ├─ SeaweedFS :8333 ┄▶ исходники
                                                   ├─ OpenSearch :9200 ┄▶ kb-v2 + techdocs-v1
                                                   ├─ docling :5002 ┄▶ конвертация PDF
                                                   └─ bge-m3 (локально) ┄▶ эмбеддинги (ingest + query пулы)
```

Воркер RQ (отдельный процесс) берёт задачу из Redis, качает файл из S3,
зовёт docling, эмбеддит через `ingest /embed` и пишет чанки в OpenSearch.

---

## 9. Два контура данных

```
 ПОЛЬЗОВАТЕЛЬСКИЕ НАБОРЫ                    ТЕХНИЧЕСКИЙ КОРПУС (tech_rag)
 любой пользователь                          только platform-admin
        │                                           │
        ▼                                           ▼
 ingest :8011 /v1/platform/rags/*            ingest :8012 /admin/techdocs/*
 (owner = sub, kind=user, private|shared)    (kind=technical, shared)
        │                                           │
        ▼                                           ▼
 OpenSearch kb-v2                             OpenSearch techdocs-v1 (alias techdocs)
        │                                           │
        ▼                                           ▼
 agentic_rag :8020 (model "rag/<id>")         tech_rag :8004
```

Через master это два разных пути:

- `POST /agents/rag_ingestion/v1/platform/rags` — пользовательские наборы
  (JWT, скоуп по `sub`);
- `POST /admin/techdocs/documents` — техкорпус (JWT + `platform-admin`).

---

## 10. Порты и БД (текущее состояние)

| Сервис | Порт | БД | Хранилище/индекс |
|---|---|---|---|
| nginx (HTTPS) | 8013 | — | — |
| nginx (HTTP) | 8005 | — | — |
| Keycloak | 8082 | Postgres/keycloak | realm `tidi` |
| master | 8000 (сервер 8111) | Postgres `5433/master_db` (опц.) | `agents.yaml` или таблица `agents` |
| epoz | 8001 | `5433/epoz_db` | Qdrant `6336/rag_docs_hybrid` |
| chat | 8002 | `5433/chat_db` | — |
| tech_rag | 8004 | `5433/techdocs_rag_db` | OpenSearch `techdocs` |
| document_chat | 8007 | `5433/ocr_llm_db` | — |
| agentic_rag | 8020 | `5433/agentic_rag` | OpenSearch `kb-v2` |
| rag_ingestion (platform) | 8011 | `5433/rag_ingest` | SeaweedFS + Redis |
| rag_ingestion (internal) | 8012 | — | — |
| Ollama | 11434 | — | модели |
| OpenSearch | 9200 | — | `kb-v2`, `techdocs-v1` |
| Qdrant | 6336 | — | `rag_docs_hybrid` |
| MinerU | 8010 | — | OCR |
| SeaweedFS | 8333 | — | `rag-docs` и др. |
| Redis | 6379 | — | очередь RQ |


---

## 11. Токены

| Токен | Кто выдаёт | Кто проверяет | Куда |
|---|---|---|---|
| JWT (Keycloak) | Keycloak | master | браузер → nginx → master |
| `X-Internal-Token` | master (per-agent секрет) | агент | master → агент :8001/8002/8004/8007/8020 |
| `X-Internal-Token` (`rag_ingestion`) | master | ingest :8011 | master → ingest platform |
| `X-User-Id` | master (из `sub`) | агент/ingest | master → агент |
| `X-Internal-Service-Token` | ingest | ingest :8012 | tech_rag, agentic_rag, воркер |
| `X-Internal-Admin-Token` | ingest | ingest :8012 | оператор, master `/admin/techdocs` |

Секреты `8012` в браузер не попадают никогда: master добавляет их
на своей стороне.
