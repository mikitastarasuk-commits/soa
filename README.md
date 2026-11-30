# CalorieTrack — мікросервіси (ЛР2 SOA)

Хмарна ІС обліку калорій, розбита на мікросервіси за bounded contexts з `task.md`.
Звіт до лабораторної — [`docs/REPORT.md`](docs/REPORT.md).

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

## Розробка

```bash
uv sync
uv run pytest
uv run ruff check . && uv run ruff format --check . && uv run ty check
```
