# Admin API: реестр агентов и технический корпус

Админский контур master. Всё требует валидный JWT и роль `platform-admin`
(иначе `401` / `403`). Роль читается из `realm_access.roles` access token.

```
Authorization: Bearer <access_token>
Content-Type: application/json
```

Заголовок `X-Internal-Admin-Token` и порт `8012` **никогда не попадают в
браузер** — это серверный секрет, master добавляет его сам.

## 1. Два админских контура

| | Реестр агентов | Технический корпус (tech_rag) |
|---|---|---|
| Префикс | `/admin/agents`, `/admin/registry` | `/admin/techdocs` |
| Что правит | список/параметры агентов в `agents.yaml` | документы общего техкорпуса |
| Наружу | требует отдельного решения (см. §4) | ок для админ-UI |
| Цель | операционное управление | загрузка PDF-статей для `tech_rag` |

Пользовательские наборы (личные корпуса `agentic_rag`) к админ-контуру не
относятся: они живут на платформенном API
`/agents/rag_ingestion/v1/platform/rags/*` и скоупятся по `sub` пользователя.

---

## 2. Реестр агентов

| Метод | Путь | Назначение |
|---|---|---|
| `GET` | `/admin/agents` | весь реестр, включая выключенных |
| `GET` | `/admin/agents/{id}` | один агент |
| `POST` | `/admin/agents` | создать (201) |
| `PATCH` | `/admin/agents/{id}` | включить/выключить, `url`, `config`, `description`, `capabilities`, `routable` |
| `DELETE` | `/admin/agents/{id}` | удалить (200 + что применилось) |
| `GET` | `/admin/registry` | статус: `backend`/`source`, `version`, `loaded_at`, счётчики |
| `POST` | `/admin/registry/reload` | перечитать хранилище в память (yaml — файл, postgres — таблицу) |
| `POST` | `/admin/registry/import` | залить `agents.yaml` в хранилище (для postgres — файл → БД) |
| `GET` | `/admin/registry/export` | текущий реестр как YAML (для git-ревью/откатов) |

Семантика:

- Источник истины — `REGISTRY_BACKEND`: `yaml` (файл) или `postgres` (таблица
  `agents`). **Мутации персистятся** в выбранное хранилище, а не живут только
  в памяти — изменение переживает рестарт.
- В памяти master всегда держит актуальный снапшот; изменение
  описания/`capabilities` пересчитывает векторы роутинга, изменение
  `url`/конфига инвалидирует http-адаптер агента. Применяется сразу.
- `reload` нужен, когда хранилище изменилось мимо API; `import` — когда
  `agents.yaml` надо перенести в БД (git-деплой при postgres-режиме).

**Риск:** `PATCH .../url` позволяет админу указать произвольный адрес, и master
начнёт проксировать туда (по сути SSRF). Публиковать мутирующие ручки реестра
наружу — отдельное решение; безопаснее держать их за внутренним контуром, а
наружу отдавать только чтение.

---

## 3. Технический корпус (`/admin/techdocs`)

Тонкий прокси master → ingest (`:8012/admin/techdocs/*`). Master проверяет
JWT + `platform-admin`, добавляет `X-Internal-Admin-Token` и пробрасывает
запрос как есть. Вся обработка (валидация, S3, очередь, docling, индексация)
остаётся в ingest; статусы и ошибки ingest идут насквозь.

| Метод | Путь | Назначение |
|---|---|---|
| `POST` | `/admin/techdocs/documents` | загрузить файлы (multipart, 1..N) |
| `POST` | `/admin/techdocs/imports/archive` | bulk-zip с PDF |
| `POST` | `/admin/techdocs/documents/from-bucket` | импорт из S3-бакета |
| `GET` | `/admin/techdocs/documents` | список документов |
| `GET` | `/admin/techdocs/status` | счётчики корпуса |
| `DELETE` | `/admin/techdocs/documents/{id}` | удалить документ |
| `POST` | `/admin/techdocs/reindex` | переиндексировать весь корпус |
| `POST` | `/admin/techdocs/documents/{id}/reindex` | переиндексировать один |
| `POST` | `/admin/techdocs/sync` | синк с S3-бакетом (diff) |
| `PATCH` | `/admin/techdocs/config` | `prompt` / `temperature` / `top_k` / `score_threshold` |

`POST /admin/techdocs/init` наружу не выносится — корпус инициализируется
автоматически при старте ingest.

### 3.1. Жизненный цикл загрузки

`POST /documents` **принимает** файл и возвращает `202`, а не «готово»:

```
202 {documents:[{id, filename, status:"pending", duplicate_of:null}]}
    └─ воркер: docling → чанки → bge-m3 → OpenSearch techdocs-v1
       status: pending → processing → success | empty | failed
```

UI после загрузки должен **опрашивать `GET /status`** (или `GET /documents`),
пока `pending == 0`.

Поля статуса корпуса: `total`, `ready`, `failed`, `empty`, `pending`, `chunks`,
`has_pending`.

### 3.2. Правила приёма

- Допустимые расширения — в ingest (`ingest.env`/`app/config.py`): `.pdf` и др.
  Неверное расширение → `415`.
- Превышение размера файла или квоты набора → `413`.
- Повторная загрузка того же контента → не дублируется, возвращается
  `duplicate_of` существующего документа (дедуп по `content_hash`).
- Ошибки конвертации → статус `failed` + поле `error` у документа.

### 3.3. Конфиг набора

`PATCH /admin/techdocs/config` меняет параметры генерации/поиска набора
`kind='technical'`: `prompt`, `temperature`, `top_k`, `score_threshold`.
`score_threshold` влияет на то, какие чанки tech_rag вообще принимает в ответ
(при `0` kNN отдаёт соседей даже на вопрос вне корпуса — для жёсткого отказа
поднимите порог).

---

## 4. Nginx

По умолчанию `/api/admin/` закрыт (`return 404`). Для админ-UI открывайте
**точечно**, самым длинным префиксом:

```nginx
# открыть загрузку технического корпуса
location /api/admin/techdocs/ {
    proxy_pass http://127.0.0.1:8111/admin/techdocs/;
    client_max_body_size 200m;
    proxy_request_buffering off;      # мультипарт не буферизуем
    proxy_read_timeout 3600s;
}

# остальное админское — по-прежнему закрыто
location /api/admin/ { return 404; }
```

Обратите внимание: `proxy_pass` идёт на фактический порт master (в доках
`frontend-auth.md` это `8111`; в текущем `.env` master слушает `8000` — при
интеграции сведите к одному значению).

Реестр агентов (`/admin/agents`, `/admin/registry`) наружу открывать не
рекомендуется из-за риска SSRF через `PATCH url`.

---

## 5. Ошибки

Единый формат:

```json
{"error": {"message": "...", "type": "...", "param": null, "code": null}}
```

| Код | Смысл |
|---|---|
| `401` | нет/невалиден токен |
| `403` | токен валиден, но нет `platform-admin` |
| `409` | корпус не инициализирован / конфликт |
| `413` | превышен размер или квота |
| `415` | неподдерживаемое расширение |
| `502` | ingest недоступен |

---

## 6. Проверка из консоли

```bash
export TOKEN='<access_token пользователя с platform-admin>'
export M=http://127.0.0.1:8000

curl -s -H "Authorization: Bearer $TOKEN" $M/admin/registry | jq
curl -s -H "Authorization: Bearer $TOKEN" $M/admin/techdocs/status | jq
curl -s -H "Authorization: Bearer $TOKEN" \
  -F "files=@/path/to/article.pdf" $M/admin/techdocs/documents | jq
```

---

## См. также

- [service-schemes.md](service-schemes.md) — схемы взаимодействия сервисов
  по каждому агенту (порты, зависимости, токены).
- [frontend-auth.md](frontend-auth.md) — авторизация и пользовательский API.
