# Стек логов TIDI: Promtail + Loki + Grafana

Три upstream-контейнера плюс одноразовый `config`, который раскладывает
конфиги из репозитория в volume. Никаких Dockerfile'ов и никаких
host-specific путей в compose.

## Кто есть кто

| Компонент | Роль | Аналогия |
|---|---|---|
| **Promtail** | читает `*.log`, разбирает JSON, проставляет labels и отправляет в Loki | курьер: доставляет, но не хранит |
| **Loki** | хранит логи и отвечает на запросы по labels/полям | склад + поисковик |
| **Grafana** | UI: поиск, дашборды, графики, алерты | витрина |

Почему не ELK: Elasticsearch/Kibana для семи сервисов требуют заметно больше
RAM и диска, а нужного — поиска по `request_id` и панелей по `agent_id` —
Loki достигает дешевле. Loki индексирует только labels, тело строки читает
при запросе; поэтому 30 дней логов на этом объёме — это гигабайты, а не
десятки.

> Promtail переведён Grafana Labs в maintenance: новых фич не будет, но для
> чтения файлов он работает. Когда сервисы переедут в контейнеры, тот же
> конфиг заменяется на Grafana Alloy с `docker_sd` (см. docs/logging.md).

Подробный контракт записи и события — [../../docs/logging.md](../../docs/logging.md).

## Запуск

```bash
cp .env.example .env
$EDITOR .env                  # GRAFANA_ADMIN_PASSWORD
docker compose up -d
docker compose ps
docker compose logs -f promtail
```

Конфиги копируются в volume контейнером `config` один раз. После правки
`loki-config.yml`/`promtail-config.yml`/провижининга/дашборда:

```bash
docker compose up -d --force-recreate config
docker compose up -d
```

Grafana: `http://<host>:3013` (порт и bind — в `.env`).
Дашборд: папка **TIDI** -> **TIDI / агенты и логи**.

## Порты и доступ

- **Grafana** публикуется на `0.0.0.0:3013` по умолчанию — её можно открыть
  с другой машины. Требуется логин; наружу без TLS — только в доверенной
  сети или через nginx.
- **Loki** по умолчанию `127.0.0.1:3101`: у него нет аутентификации.
  Grafana обращается к нему по внутренней docker-сети, снаружи API не нужен.
  Если очень нужно — `LOKI_BIND=0.0.0.0`, но это открытый доступ ко всем
  логам.
- **Promtail** портов не публикует: он только читает файлы и шлёт в Loki.

Порты не стандартные (3101/3013), чтобы не конфликтовать с `cognitum-loki`
(3100) и `open-webui` (3000) на том же хосте.

## Откуда берутся логи

`TIDI_LOG_DIR` (по умолчанию `./logs`, т.е. `deploy/logging/logs`) монтируется
в Promtail как `/var/log/tidi` только для чтения. Монтируется только этот
каталог, а не домашнее дерево.

Promtail читает `*.log` и берёт `service`, `agent_id`, `event` из **самой
JSON-записи**, а не из имени файла. Поэтому:

- имена файлов и каталоги репозиториев не важны;
- новый агент = писать JSON в любой `*.log` в этом каталоге, конфиг менять
  не нужно;
- достаточно одного job'а на все сервисы.

Запуск сервиса в dev (без sudo):

```bash
nohup python main.py >> deploy/logging/logs/master.log 2>&1 &
```

`service` в записи задаёт `setup_logging(service="...")`, имя файла — просто
метка для человека.

Строки без JSON (трейсбек до `setup_logging`) не теряются: `json` stage с
`on_failure: skip` оставляет их как есть, без labels.

## Почему нет Dockerfile'ов

Используются исходные образы `grafana/loki`, `grafana/promtail`,
`grafana/grafana`. Конфиги лежат в репозитории, но Loki (uid 10001) и
Grafana (uid 472) не могут прочитать их из домашнего каталога с правами
`0700`. Поэтому одноразовый контейнер `config` (root) копирует их в volume
`tidi_config` с правами `a+rX`, и сервисы читают уже оттуда.

На сервере, где конфиги можно положить в `/etc/tidi-logging` (0755),
вариант ещё проще: bind-mount и удалить `config`-сервис. Здесь оставлен
`config`, чтобы стек работал из-под любого пользователя без прав на хосте.

## Цвета дашборда

Цвета данных заданы в
[dashboards/tidi-agents.json](grafana/dashboards/tidi-agents.json): агенты и
слои роутинга раскрашены в гамму `#0abab5`/`#158683`. Фон и тема — нативные
Grafana (переключение в профиле), тема по умолчанию `GRAFANA_DEFAULT_THEME=dark`.

Полную перекраску фона/текста Grafana OSS не поддерживает: это требует
правки собранных ресурсов, которая ломается при обновлении. Поэтому от неё
отказались — только данные в брендовых цветах.

## Хранение и ротация

- Loki: 30 дней (`retention_period: 720h`), файловое хранилище в volume
  `loki_data`.
- Локальные `*.log`: `logrotate.d/tidi` — 14 дней, `copytruncate` (процесс
  держит файл открытым). Установка:
  `sudo cp logrotate.d/tidi /etc/logrotate.d/tidi`.
- Без logrotate файлы растут бесконечно — это отдельная проблема, независимая
  от Loki.

## Проверка

```bash
curl -s http://127.0.0.1:3101/ready
docker compose exec grafana wget -qO- http://localhost:3000/api/health
```

И запрос с известным `X-Request-Id` -> Grafana Explore ->
`{project="tidi"} | json | request_id="..."`.

## Частые проблемы

- **Пусто в Grafana** — проверьте, что в `TIDI_LOG_DIR` есть `*.log` с
  JSON-строками: `tail -1 deploy/logging/logs/master.log`.
- **`permission denied` у Promtail** — каталог должен быть читаем; Promtail
  работает от root, но проверьте, что смонтирован именно `TIDI_LOG_DIR`.
- **Порт занят** — измените `GRAFANA_PORT`/`LOKI_PORT` в `.env`.
- **Grafana не стартует** — не задан `GRAFANA_ADMIN_PASSWORD`; compose
  падает на `:?` осознанно.
- **Конфиг не подхватился** — повторите `up -d --force-recreate config`.
