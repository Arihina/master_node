# Frontend: регистрация, авторизация и работа с master

Коротко: **пароли и логин — только на стороне Keycloak**, фронт получает
JWT по Authorization Code + PKCE и дальше ходит с ним в master через nginx.

---

## 1. Схема

```
браузер/приложение ──(1) login/registration──▶ Keycloak
        │                                      │
        │◀────────(2) code + redirect──────────┘
        │
        ├──(3) code + code_verifier──▶ Keycloak /token
        │◀────────(4) access_token ────────────┘
        │
        └──(5) Authorization: Bearer <access_token>──▶ nginx /api/ ──▶ master
```

- Фронт **не хранит пароли** и не вызывает `grant_type=password`.
- Фронт **не знает client secret** — клиент `master-node` публичный.
- Keycloak выдаёт JWT; master проверяет подпись, `iss`, `aud`, `exp`, `sub` и роли.
- Агенты (epoz, chat, tech_rag, …) напрямую не вызываются — только через master.

---

## 2. URL-ы

### 2.1. Контракт текущего контура (HTTPS, HTTP)

Один и тот же стек отдаётся наружу двумя входами nginx:

- `https://<ПУБЛИЧНЫЙ_IP>:8013` (самоподписанный сертификат);
- `http://<ПУБЛИЧНЫЙ_IP>:8005` (без TLS).

`<ПУБЛИЧНЫЙ_IP>` — белый IP сервера (без схемы). Значения фиксированные,
фронт использует их **как есть**.

#### Веб (HTTPS, порт 8013)

| Что | Значение |
|---|---|
| OIDC authority | `https://<ПУБЛИЧНЫЙ_IP>:8013/auth/realms/tidi` |
| API base URL | `https://<ПУБЛИЧНЫЙ_IP>:8013/api` |
| Web redirect URI | `https://<ПУБЛИЧНЫЙ_IP>:8013/callback` |
| Web origin | `https://<ПУБЛИЧНЫЙ_IP>:8013` |
| client_id | `master-node` |
| scope | `openid profile email` |

Веб ходит **только** по HTTPS: на plain-HTTP origin (`http://IP:…`) в браузере
нет `crypto.subtle`, и PKCE (`oidc-client-ts`/`keycloak-js`) падает. Поэтому
`http://…:8005/` в браузере использовать нельзя.

#### Мобилка (HTTP, порт 8005)

| Что | Значение |
|---|---|
| OIDC authority | `http://<ПУБЛИЧНЫЙ_IP>:8005/auth/realms/tidi` |
| API base URL | `http://<ПУБЛИЧНЫЙ_IP>:8005/api` |
| Mobile redirect URI | `ru.tidi.assistant:/oauth2redirect` |

#### Issuer

Keycloak строит `issuer` из того, через какой вход пришёл запрос, поэтому
токены имеют **два разных `iss`**:

- веб → `https://<ПУБЛИЧНЫЙ_IP>:8013/auth/realms/tidi`;
- мобильное приложение → `http://<ПУБЛИЧНЫЙ_IP>:8005/auth/realms/tidi`.

Master принимает оба (см. `KEYCLOAK_ISSUERS` в
[authentication.md](authentication.md)).

Эти же redirect URI / web origin зарегистрированы в клиенте `master-node`
(в `tidi-realm.json` через `${PUBLIC_IP}`). Использовать ровно эти строки.

### 2.2. Локальная разработка

| Что | Значение |
|---|---|
| Сайт | `http://localhost:3000` |
| API master | `http://127.0.0.1:8111` (напрямую) или `http://127.0.0.1:8005/api` (через nginx) |
| OIDC authority | `http://127.0.0.1:8082/auth/realms/tidi` |
| Redirect URI (web) | `http://localhost:3000/auth/callback` |

### 2.3. OIDC-эндпоинты

Все пути — относительно `{authority}`:

| Назначение | Путь |
|---|---|
| Discovery (не обязателен, но полезен) | `/.well-known/openid-configuration` |
| Логин (Authorization Code + PKCE) | `/protocol/openid-connect/auth` |
| Обмен кода / refresh | `/protocol/openid-connect/token` |
| Профиль пользователя | `/protocol/openid-connect/userinfo` |
| Logout | `/protocol/openid-connect/logout` |
| Регистрация | `/protocol/openid-connect/registrations` |
| Личный кабинет | `/account/` |
| JWKS (только master, фронту не нужен) | `/protocol/openid-connect/certs` |

---

## 3. Регистрация

Сейчас в realm `tidi` **регистрация открыта** (`registrationAllowed: true`),
**без подтверждения email** (`verifyEmail: false`) и без SMTP — это временный
режим для пилота. email не проверяется. При этом `duplicateEmailsAllowed: false`
(два аккаунта с одной почтой нельзя) и `editUsernameAllowed: false`.

Новый пользователь сразу `enabled` и может логиниться. `platform-user`
выдаётся **автоматически**: он входит в composite дефолтной роли
`default-roles-tidi` (поле `defaultRole` + composite в `tidi-realm.json`),
которую получает каждый новый пользователь. `platform-admin` автоматически не
выдаётся — только вручную (см. §7 и [docs/admin-api.md](admin-api.md)).

Realm settings → **Login**:

- **выключить регистрацию** — `User registration` → OFF → Save. Тогда
  пользователей заводит только админ (Users → Add user);
- **включить подтверждение email** — `Verify email` → ON плюс SMTP
  (Realm settings → Email). Без SMTP подтверждение не заработает, и
  `resetPasswordAllowed: true` («Забыли пароль?») тоже не отправит письмо;
- `bruteForceProtected: true` уже включён — перебор паролей ограничен.

Как открыть регистрацию из приложения (не через ссылку на странице логина):
`GET {authority}/protocol/openid-connect/registrations` с **теми же**
`client_id`, `response_type=code`, `scope`, `redirect_uri`, `state`,
`code_challenge`, `code_challenge_method=S256`, что и при логине. Это hosted-
страница Keycloak.

После регистрации:

- `Verify email` выключен (сейчас так) — Keycloak сразу возвращает `code` на
  `redirect_uri`, дальше обычный обмен кода на токен;
- `Verify email` включён — сначала подтверждение почты, потом логин.

---

## 4. Авторизация: Authorization Code + PKCE

### 4.1. Шаги

1. Сгенерировать `code_verifier` (43–128 символов) и
   `code_challenge = BASE64URL(SHA256(code_verifier))`.
2. Сгенерировать `state` (случайная строка) и сохранить его.
3. Редирект на `{authority}/protocol/openid-connect/auth` с параметрами:
   `client_id=master-node`, `response_type=code`, `scope=openid profile email`,
   `redirect_uri`, `state`, `code_challenge`, `code_challenge_method=S256`.
4. Пользователь логинится на странице Keycloak.
5. Keycloak возвращает на `redirect_uri?code=...&state=...`.
6. Проверить `state`, отправить `code` + `code_verifier` на `/token`.
7. Получить `access_token`, `refresh_token`, `id_token`, `expires_in`.
8. В API ходить с `Authorization: Bearer <access_token>`.

### 4.2. Реализация

Логин и обмен кода — по шагам из 4.1, это стандартный Authorization Code +
PKCE (S256). Для типовых клиентов подходят готовые OIDC-библиотеки
(oidc-client-ts / keycloak-js для SPA, AppAuth для мобильных) — они делают
PKCE и refresh автоматически.

### 4.3. Refresh

Тот же эндпоинт `/token`, но с `grant_type=refresh_token` и параметром
`refresh_token`. Ответ — новый `access_token` (и, при ротации, новый
`refresh_token`).

Access token живёт 12 часов (значение `accessTokenLifespan` в realm, но полагаться на это
не стоит: при `401` пробуйте `refresh`, если не вышло — на логин. Refresh
работает, пока жива SSO-сессия Keycloak (idle 30 минут, максимум 10 часов).

### 4.4. Logout

`GET {authority}/protocol/openid-connect/logout` с параметрами `id_token_hint`
(рекомендуется) и `post_logout_redirect_uri`. `post_logout_redirect_uri` должен
быть в `post.logout.redirect.uris` клиента. Перед редиректом очистите локальные
токены.

### 4.5. Claims и роли

Полезные поля access token:

| Claim | Смысл |
|---|---|
| `sub` | UUID пользователя (master использует его как `user_id`) |
| `realm_access.roles` | роли, в т.ч. `platform-user` / `platform-admin` |
| `email`, `preferred_username`, `name` | профиль для UI |
| `exp` | когда истекает |


---


## 5. Мобильное приложение

### 5.1. Общие правила

- Только **Authorization Code + PKCE**, без client secret.
- Redirect URI — кастомная схема `ru.tidi.assistant:/oauth2redirect`
  (зарегистрирована в клиенте `master-node`).
- Токены — в **Keychain (iOS)** / **EncryptedSharedPreferences или Keystore
  (Android)**, не в обычных настройках.
- Запросы — по HTTP на `http://<ПУБЛИЧНЫЙ_IP>:8005`
- При `401` — refresh; если refresh не удался — logout и повторный логин.

### 5.2. Redirect URI

В Keycloak (Clients → `master-node` → Settings → Valid redirect URIs)
зарегистрирована одна схема:

```
ru.tidi.assistant:/oauth2redirect
```

Приложение обязано использовать ровно эту строку. Не используйте `*` для
мобильных схем. Если библиотека формирует схему с `//`
(`ru.tidi.assistant://oauth2redirect`) — регистрируйте и используйте именно
тот вариант с `//`.

### 5.3. Logout (мобильное)

Правильный logout — через end-session endpoint Keycloak, чтобы завершить
SSO-сессию, а не просто удалить локальные токены.

1. Приложение сохраняет **ID token** (не только access token) — он нужен как
   `id_token_hint`.
2. Открыть в браузере/CustomTab:

   ```
   {authority}/protocol/openid-connect/logout?id_token_hint=<ID_TOKEN>&post_logout_redirect_uri=ru.tidi.assistant%3A%2Foauth2redirect
   ```

3. Keycloak завершает сессию и редиректит на `ru.tidi.assistant:/oauth2redirect`.
4. Приложение ловит этот deep link (он придёт **без** `code`), очищает
   локальные токены и показывает экран логина.

`post_logout_redirect_uri` уже зарегистрирован в `post.logout.redirect.uris`
клиента. Всегда передавайте `id_token_hint` — без него Keycloak покажет
страницу подтверждения «выйти?».

---

## 6. Работа с master API

Base URL — `http://<ПУБЛИЧНЫЙ_IP>:8005/api` (через nginx). Заголовки:

```
Authorization: Bearer <access_token>
Content-Type: application/json
```

### 6.1. Эндпоинты

| Метод | Путь (через nginx) | Назначение |
|---|---|---|
| `GET` | `/api/v1/models` | список агентов как моделей + `auto` |
| `POST` | `/api/route` | resolve: какого агента выберет `auto` (без генерации) |
| `POST` | `/api/v1/chat/completions` | чат (OpenAI Chat Completions) |
| `POST` | `/api/v1/responses` | чат (OpenAI Responses) |
| `POST` | `/api/agents/{agent_id}/v1/platform/conversations` | создать чат |
| `GET` | `/api/agents/{agent_id}/v1/platform/conversations` | список чатов |
| `GET` | `/api/agents/{agent_id}/v1/platform/conversations/{id}/messages` | история |
| `POST` | `/api/agents/{agent_id}/v1/chat/completions/{id}/feedback` | фидбэк |
| `GET` | `/api/agents/{agent_id}/v1/chat/completions/{id}/sources` | источники |

`agent_id` — это `id` агента из `/api/v1/models` (например, `epoz`, `chat`,
`tech_rag`, `document_chat`, `agentic_rag`).

### 6.2. Новый чат с автороутингом

Последовательность запросов:

1. `POST /route` с `{"message": ...}` — вернёт `{"agent": "<id>"}`.
2. `POST /agents/{agent}/v1/platform/conversations` с `{"title": ...}` —
   вернёт `{"id": ...}` чата.
3. `POST /v1/chat/completions` с `model: <agent>`, `conversation_id: <id>`
   и `messages`.

### 6.3. Stateless-вариант

Если история не нужна — `POST /v1/chat/completions` с `model: "auto"` и
`messages`, без `conversation_id`. Кто ответил — поле `model` в ответе.

### 6.4. Стрим (SSE)

В теле запроса `"stream": true`. `EventSource` не подходит — он не передаёт
`Authorization`, поэтому нужен `fetch` + `ReadableStream`: разбирайте события
`data: {...}` до `data: [DONE]`.

Nginx должен быть настроен с `proxy_buffering off`, иначе стрим «залипнет».

### 6.5. Ошибки

Формат:

```json
{"error": {"message": "...", "type": "invalid_request_error", "param": null, "code": null}}
```

| Код | Что делать |
|---|---|
| `401` | токен истёк/невалиден → refresh, иначе login |
| `403` | токен валиден, но нет прав (например, не админ) → показать «нет доступа» |
| `400` | неверный запрос → показать сообщение |
| `404` | агент/чат/ресурс не найден |
| `502` | агент недоступен → «сервис временно недоступен» |

---

## 7. Роли в UI

- `platform-admin` — показывать админ-раздел (управление реестром агентов).
- `platform-user` — обычный пользователь.
- Роли читаются из `realm_access.roles` access token.
- Админ **не получает** доступ к чужим чатам: скоупинг по `sub` остаётся в
  агентах. Если нужен «просмотр от имени пользователя» — это отдельная фича,
  не в этом контуре.

Админ-ручки (реестр агентов и технический корпус) и как открыть их в nginx —
[admin-api.md](admin-api.md).

---

## 8. Nginx

### 8.1. Текущая схема

Сейчас nginx на порту `8005` проксирует `/api/` на master `127.0.0.1:8111`.
Этого достаточно для API, но **не для логина**: фронту нужен Keycloak.

Минимальный рабочий блок для текущего HTTP-контура:

```nginx
server {
    listen 8005;
    server_name _;

    client_max_body_size 200m;

    location /api/ {
        # слэш на конце обязателен: /api/v1/chat/completions -> /v1/chat/completions
        proxy_pass http://127.0.0.1:8111/;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;

        # SSE: без этого стрим буферизуется и «залипает»
        proxy_buffering off;
        proxy_cache off;
        proxy_read_timeout 3600s;
        proxy_send_timeout 3600s;
    }

    # админку master наружу не отдаём
    location /api/admin/ {
        return 404;
    }
}
```

Дальше итоговая схема для текущего контура (HTTP, белый IP, без домена).

### 8.2. Итоговая схема (два входа: HTTP, HTTPS)

Один стек, два `server`-блока nginx, оба проксируют на те же бэкенды:

- **`8005` (HTTP)** — мобилка: `/api/` + `/auth/` (и SPA, но в браузере им не
  пользоваться — см. §2.1);
- **`8013` (HTTPS, самоподписанный серт)** — веб: `/api/` + `/auth/` + SPA.

Роутинг одинаковый:

- `/api/` → master `127.0.0.1:8111`;
- `/auth/` → Keycloak `127.0.0.1:8082`;
- `/` → SPA.

Блок `8005` (HTTP):

```nginx
server {
    listen 8005;
    server_name _;

    client_max_body_size 200m;

    # админку master наружу не отдаём
    location /api/admin/ { return 404; }

    location /api/ {
        # слэш обязателен: /api/v1/chat/completions -> /v1/chat/completions
        proxy_pass http://127.0.0.1:8111/;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;

        # SSE
        proxy_buffering off;
        proxy_cache off;
        proxy_read_timeout 3600s;
        proxy_send_timeout 3600s;
    }

    # админ-консоль Keycloak наружу не отдаём
    location /auth/admin/ { return 404; }

    location /auth/ {
        # БЕЗ слэша: сохраняем /auth/... (Keycloak работает с относительным путём)
        proxy_pass http://127.0.0.1:8082;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Forwarded-Port $server_port;
    }

    # SPA
    location / {
        root /var/www/app;
        try_files $uri $uri/ /index.html;
    }
}
```

Блок `8013` (HTTPS) — тот же роутинг плюс TLS и SPA-fallback:

```nginx
server {
    listen 8013 ssl;
    server_name _;

    ssl_certificate     /etc/nginx/ssl/cert.pem;
    ssl_certificate_key /etc/nginx/ssl/key.pem;

    client_max_body_size 200m;

    location /api/admin/ { return 404; }

    location /api/ {
        proxy_pass http://127.0.0.1:8111/;
        proxy_http_version 1.1;
        proxy_set_header Host $http_host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Forwarded-Port $server_port;
        proxy_buffering off;
        proxy_cache off;
        proxy_request_buffering off;
        proxy_connect_timeout 60s;
        proxy_send_timeout 3600s;
        proxy_read_timeout 3600s;
    }

    location /auth/admin/ { return 404; }

    location /auth/ {
        proxy_pass http://127.0.0.1:8082;
        proxy_http_version 1.1;
        proxy_set_header Host $http_host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Forwarded-Host $http_host;
        proxy_set_header X-Forwarded-Port $server_port;
    }

    # SPA. /index.html обязателен: иначе 404 на /callback и рефреше SPA.
    location / {
        root /var/www/app;
        try_files $uri $uri/ /index.html;
    }
}
```

Самоподписанный серт генерируется на сервере:

```bash
mkdir -p /etc/nginx/ssl
openssl req -x509 -newkey rsa:2048 -nodes -days 365 \
  -keyout /etc/nginx/ssl/key.pem -out /etc/nginx/ssl/cert.pem \
  -subj "/CN=<ПУБЛИЧНЫЙ_IP>"
```

Keycloak (compose/run) должен быть с относительным путём:

```env
KC_HTTP_RELATIVE_PATH=/auth
KC_PROXY_HEADERS=xforwarded
```

Keycloak строит issuer из forwarded-заголовков, поэтому для веба он будет
`https://<ПУБЛИЧНЫЙ_IP>:8013/auth/realms/tidi`, для мобилки —
`http://<ПУБЛИЧНЫЙ_IP>:8005/auth/realms/tidi`. Master принимает оба. В `.env` master:

```env
KEYCLOAK_ISSUER=http://<ПУБЛИЧНЫЙ_IP>:8005/auth/realms/tidi
KEYCLOAK_ISSUERS=https://<ПУБЛИЧНЫЙ_IP>:8013/auth/realms/tidi
KEYCLOAK_JWKS_URL=http://127.0.0.1:8082/auth/realms/tidi/protocol/openid-connect/certs
```

> JWKS можно тянуть по внутреннему `127.0.0.1:8082`, но там тоже есть префикс
> `/auth` из-за `KC_HTTP_RELATIVE_PATH`. `issuer`/`issuers` обязаны быть
> публичными (теми, что реально попадают в `iss` токена).

### 8.3. Чек-лист nginx

- [ ] `/api/` → `http://127.0.0.1:8111/` **со слэшем** в `proxy_pass`.
- [ ] `/auth/` → `http://127.0.0.1:8082` **без слэша** (путь сохраняется).
- [ ] `/auth/admin/` и `/api/admin/` наружу не отдаются.
- [ ] `proxy_buffering off` на `/api/` (SSE).
- [ ] `client_max_body_size` ≥ 100–200 МБ (документы/аудио).
- [ ] `proxy_read_timeout`/`proxy_send_timeout` большие (долгие ответы).
- [ ] Порты агентов (`8001/8002/8004/8007/8020/8011/8012`) не проксируются.
- [ ] `X-Forwarded-For/Proto/Host/Port` проброшены и в master, и в Keycloak.
- [ ] Веб-вход `8013` слушает `ssl`, `ssl_certificate`/`ssl_certificate_key` заданы, порт открыт в файрволе.
- [ ] `try_files ... /index.html` в SPA-локации (иначе 404 на `/callback`).

---

## 9. Частые ошибки

| Симптом | Причина |
|---|---|
| `Invalid parameter: redirect_uri` | URI в приложении не совпадает с зарегистрированным (порт, схема, слэш) |
| `401`, в токене `aud` без `master-node` | не сработал audience mapper в клиенте |
| `401`, `iss` другой | `KEYCLOAK_ISSUER` в master не совпадает с issuer токена (сменился домен/схема) |
| `403` на `/admin` | у пользователя нет `platform-admin` |
| CORS на `/token` | origin фронта не добавлен в **Web origins** клиента |
| Стрим не идёт | nginx буферизует (`proxy_buffering on`) |
| `404` на `/api/v1/...` | в `proxy_pass` нет слэша, master получил `/api/v1/...` |
| Токен «просрочен» через 5 минут | старый access token; перевыпустите (сейчас 12 ч) |
| `EventSource` не работает | он не умеет `Authorization` — используйте `fetch` |
| Логин редиректит на `localhost` | в клиенте не добавлен production redirect URI |
| PKCE-логин падает на `http://IP:…` | на plain-HTTP origin нет `crypto.subtle` (WebCrypto) — веб должен работать по `https://…:8013` |
| После редиректа на `/auth/callback` — 404/страница Keycloak | `/auth/*` проксируется в Keycloak; callback должен быть вне `/auth/` (например `/callback`) |

---

## 10. Полезное для отладки

- Discovery: `{authority}/.well-known/openid-configuration` — покажет все
  эндпоинты и `issuer`.
- Токен можно распаковать на [jwt.io](https://jwt.io).
- Для проверки master без фронта есть dev-страница
  [deploy/keycloak/dev-login.html](../deploy/keycloak/dev-login.html) — она
  делает PKCE-логин и показывает access token. Только для локальной отладки.

## См. также

- [docs/authentication.md](authentication.md) — как master валидирует JWT.
- [docs/roles.md](roles.md) — роли `user` / `admin` и права.
- [docs/admin-api.md](admin-api.md) — админ-ручки: реестр агентов и технический
  корпус (`/admin/agents`, `/admin/registry`, `/admin/techdocs`).
- [docs/service-schemes.md](service-schemes.md) — схемы взаимодействия сервисов
  по каждому агенту (порты, зависимости, токены).
- [docs/keycloak-glossary.md](keycloak-glossary.md) — термины Keycloak.
- [deploy/keycloak/README.md](../deploy/keycloak/README.md) — развёртывание.
