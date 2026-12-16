# Deploy: единая инфраструктура платформы

Один `docker compose` поднимает общую инфраструктуру:

- **Postgres** — инстанс `5433`; на нём `keycloak` и `epoz_db`, плюс
  `master_db` для режима `REGISTRY_BACKEND=postgres` (сейчас используется
  `yaml`); `init-db.sh` заранее создаёт базы всех агентов;
- **Qdrant** — инстанс `6336` для `epoz`;
- **Keycloak** — IdP (realm `tidi`).

Всё слушает только `127.0.0.1`, наружу ходит только nginx.

> Часть агентов пока держит собственные Postgres на портах `5434–5438`.
> Перевод всех на общий `5433` — план, см. [../docs/plan.md](../docs/plan.md)
> («Консолидация Postgres»).

## Запуск

```bash
cd deploy
cp .env.example .env
# задайте POSTGRES_PASSWORD, KC_ADMIN_PASSWORD, PUBLIC_IP
docker compose up -d
docker compose ps
```

При первом старте `init-db.sh` создаёт базы (дальше рестарты их не трогают).

## Порты

| Сервис | Хост-порт | Контейнер | Комментарий |
|---|---|---|---|
| Postgres | `127.0.0.1:5433` | 5432 | `keycloak`, `epoz_db`; `master_db` — для postgres-режима реестра; остальные базы созданы `init-db.sh` |
| Qdrant | `127.0.0.1:6336` | 6333 | `epoz`, коллекция `rag_docs_hybrid` |
| Keycloak | `127.0.0.1:8082` | 8080 | путь `/auth`, наружу через nginx |

## Агент → база

| Агент | Postgres | Комментарий |
|---|---|---|
| `master` | `5433/master_db` | если `REGISTRY_BACKEND=postgres`; сейчас реестр в `agents.yaml` |
| `epoz` | `5433/epoz_db` | общий инстанс |
| `chat` (slave_chat) | `5433/chat_db` | общий инстанс |
| `tech_rag` | `5433/techdocs_rag_db` | общий инстанс; поиск — OpenSearch `techdocs`, не Qdrant |
| `document_chat` | `5433/ocr_llm_db` | общий инстанс |
| `rag_ingestion` | `5433/rag_ingest` | общий инстанс |
| `agentic_rag` | `5433/agentic_rag` | общий инстанс |

`init-db.sh` уже создаёт в общем Postgres базы `master_db`, `epoz_db`,
`techdocs_rag_db`, `chat_db`, `ocr_llm_db`, `agentic_rag`, `rag_ingest`,
`keycloak`.

## Keycloak

Realm и пользователи — [keycloak/README.md](keycloak/README.md). Кратко:

- админ-консоль: `http://127.0.0.1:8082/auth/admin/` (наружу закрыта, см. nginx);
- OIDC authority наружу: `https://<PUBLIC_IP>:8013/auth/realms/tidi`,
  `http://<PUBLIC_IP>:8005/auth/realms/tidi`.

## Остановка и данные

```bash
docker compose down          # контейнеры останавливаются, данные сохраняются
docker compose down -v       # удалить и данные (БД, Qdrant, realm)
```

## Резервное копирование

```bash
docker compose exec postgres pg_dumpall -U postgres > dump.sql
```

Qdrant — снапшот коллекций через его API или копия volume `qdrant_data`.
