# CalorieTrack — мікросервіси (ЛР2 SOA)

Хмарна ІС обліку калорій, розбита на мікросервіси за bounded contexts з `task.md`.
Кожна лабораторна — в окремій гілці (`lab2`, `lab3`, …).

## Склад

| Контейнер | Роль | Доступ з хоста |
|---|---|---|
| `gateway` (Traefik v3) | API Gateway / edge service, server-side LB | http://localhost:8088, дашборд http://localhost:8089 |
| `consul` | Service discovery + health checks | http://localhost:8500 |
| `rabbitmq` | Message broker (topic exchange, DLQ) | http://localhost:15672 (`calorie` / `calorie`) |
| `postgres` | окрема БД і користувач для кожного сервісу | — |
| `catalog` ×2 | Food Catalog: продукти, пошук | `/api/catalog/...` |
| `goals` | Nutrition Goals: ціль, вага, добова норма | `/api/goals/...` |
| `diary` ×2 | Food Diary (core): щоденник, ліміт | `/api/diary/...` |
| `analytics` | read model (CQRS) зі статистикою | `/api/analytics/...` |
| `notification` | консьюмер подій, «push» у лог | без публічного API |
| `keycloak` | OAuth 2.0 / OIDC authorization server (реалми `calorietrack`, `partner`) | http://localhost:8180 (`admin` / `admin`) |
| `web` | SPA для входу (Authorization Code + PKCE) і викликів API з браузера | http://localhost:3000 |
| `prometheus` | метрики (Consul SD), правила алертів | http://localhost:9090 |
| `alertmanager` | маршрутизація алертів → n8n | http://localhost:9093 |
| `grafana` | дашборд «CalorieTrack — спостережуваність» | http://localhost:3001 (`admin` / `admin`) |
| `loki` + `alloy` | централізовані JSON-логи всіх контейнерів | через Grafana → Explore |
| `jaeger` | розподілене трасування (OTLP) | http://localhost:16686 |
| `n8n` | автоматична реакція на інциденти | http://localhost:5678 (`admin@calorietrack.local` / `Calorietrack1`) |

## Запуск

```bash
docker compose up -d --build        # усе розгортається однією командою
./scripts/demo.sh                   # сценарій демонстрації всіх пунктів ЛР
docker compose up -d --scale catalog=3 --scale diary=3   # масштабування
docker compose down -v              # зупинити й видалити дані
```

Swagger кожного сервісу: `http://localhost:8088/api/<service>/docs`.

## ЛР3: SAGA, Transactional Outbox та Inbox

Додавання запису в щоденник — SAGA з оркестрацією в diary-service:

1. diary зберігає запис як `PENDING`, створює сагу з дедлайном і кладе `FoodEntryAdded` в outbox (одна транзакція), відповідає `202 Accepted` + `saga_id`;
2. analytics через inbox застосовує запис і відповідає `EntryRecorded` (outbox) — або кидає `ImplausibleIntakeError` (> 10 000 ккал/день), і повідомлення йде в DLQ;
3. diary підтверджує запис (`CONFIRMED`) або компенсує його (`CANCELLED` + `FoodEntryCancelled`) за повідомленням у DLQ чи по таймауту (`SAGA_TIMEOUT_SECONDS`, 15 с).

Журнал саги: `GET /api/diary/diary/sagas/{saga_id}`. Демо всіх сценаріїв: `./scripts/demo_saga.sh`.
Схема БД змінилась відносно ЛР2, тому перед першим запуском: `docker compose down -v`.

## ЛР4: Function calling, MCP, A2A (Gemini)

Потрібен ключ Gemini в `.env` (файл у `.gitignore`): `GEMINI_API_KEY=...`, потім `docker compose up -d`.

| Що | Як запустити |
|---|---|
| Асистент з function calling і guardrails | `uv run python -m calorie_tracker.ai.assistant --user u1 "Що я сьогодні їв?"` |
| MCP-сервер (stdio / Streamable HTTP) | `uv run python -m calorie_tracker.ai.mcp_server` або `http://localhost:8090/mcp` |
| Перевірка MCP офіційним клієнтом | `uv run python scripts/mcp_check.py http://localhost:8090/mcp` |
| A2A-агенти: Diary Agent (producer) / Nutrition Analyst (consumer) | `http://localhost:9101`, `http://localhost:9102` (`/.well-known/agent-card.json`) |
| Повне демо | `./scripts/demo_ai.sh` |

Моделі перебираються ланцюжком `GEMINI_MODELS` (за замовчуванням з `gemini-3.1-flash-lite`): при 503/429 асистент переходить до наступної моделі.

## ЛР5: Безпека сервісних API

| Вимога | Реалізація |
|---|---|
| CORS для cad.kpi.ua | `CORSMiddleware` FastAPI (`CORS_ALLOWED_ORIGINS`), Traefik заголовки не змінює |
| Auth server + сторонній IdP | Keycloak 26, реалм `calorietrack`; кнопка «Login with Partner SSO» — OIDC-брокер до реалму `partner` |
| Authorization Code grant | клієнт `calorietrack-web` (public, PKCE S256): SPA на :3000, Swagger UI «Authorize», `scripts/oauth_login.py` |
| JWT на ендпоінтах | кожен сервіс перевіряє RS256-підпис (JWKS), `iss`, `aud=calorietrack-api`, `exp` (`shared/auth.py`) |
| Окремі OAuth scopes | `catalog:read/write`, `diary:read/write`, `goals:read/write`, `analytics:read`; запис — опційні scopes |
| Багаторівнева авторизація | scope → роль (`catalog-admin` для змін каталогу) → власник даних (`sub` = `user_id`) |
| Сервіси й AI-агенти | Client Credentials (`calorietrack-agents`, роль `trusted-service`); token relay diary → catalog |
| Rate limiting | Traefik `ratelimit` 20 req/s, burst 40 на кожен сервіс |

Тестові користувачі: `alice`/`alice` (user), `admin`/`admin` (catalog-admin), `bob`/`bob` у реалмі `partner`.

```bash
docker compose down -v && docker compose up -d --build
./scripts/demo_security.sh                                    # усі сценарії ЛР5
uv run python scripts/oauth_login.py alice alice --show flow  # Authorization Code + PKCE без браузера
```

Скрипти ЛР2–ЛР4 беруть токен через `scripts/agent_token.sh`. Для асистента з хоста:
`OIDC_TOKEN_URL=http://localhost:8180/realms/calorietrack/protocol/openid-connect/token OIDC_CLIENT_ID=calorietrack-agents OIDC_CLIENT_SECRET=agents-secret`.

## ЛР6: Спостережуваність і AIOps

| Вимога | Реалізація |
|---|---|
| Метрики p50/p95/p99, throughput, error rate | `prometheus_client` у кожному сервісі (порт 9100, Consul SD) + метрики Traefik (координатор) |
| Структуровані логи з trace ID | JSON-рядок на подію з `trace_id`/`span_id` (`shared/observability.py`), Alloy → Loki |
| Розподілене трасування | OpenTelemetry (W3C `traceparent`) через HTTP, SQL і RabbitMQ (`Event.trace_context`) → Jaeger |
| Дашборд | Grafana: стан кластера, затримки, розподіл за шардами, replication lag, бізнес-метрики, логи |
| Алерти | `docker/prometheus/rules.yml`: інстанс недоступний, p99 > 500 мс, replication lag > 5 с, backlog черги, outbox |
| n8n incident response | Alertmanager → webhook n8n → контекст з Prometheus/Loki → Gemini-тріаж → тікет `INC-NNNN` у БД `incidents` (+ Slack, якщо є `SLACK_WEBHOOK_URL`) |

```bash
docker compose up -d --build
./scripts/demo_observability.sh        # навантаження + три інциденти (інстанс down, lag, затримка)
uv run python scripts/load.py --rps 8  # лише навантаження
docker compose exec postgres psql -U incidents -d incidents -c "select key, status, severity, title from incidents"
```

Replication lag — це затримка між появою події (`occurred_at`) і її обробкою read model-ом (analytics, diary saga), а також вік найстарішої події в outbox і довжина черг RabbitMQ.
Затримку для демо створює `tc netem` у мережевому просторі контейнерів catalog (sidecar `nicolaka/netshoot`).

## Розробка

```bash
uv sync
uv run pytest
uv run ruff check . && uv run ruff format --check . && uv run ty check
```
