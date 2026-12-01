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

## Розробка

```bash
uv sync
uv run pytest
uv run ruff check . && uv run ruff format --check . && uv run ty check
```
