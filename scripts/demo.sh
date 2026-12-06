#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."

TOKEN=$(./scripts/agent_token.sh)
curl() { command curl -H "Authorization: Bearer $TOKEN" "$@"; }

GW=${GW:-http://localhost:8088}
CONSUL=${CONSUL:-http://localhost:8500}
USER_ID=${USER_ID:-demo-$(date +%s)}
DAY=$(date +%F)
OATS=$(python3 -c 'import uuid; print(uuid.uuid5(uuid.UUID("6f1c1d5e-1a3b-4d2a-9a51-1b6a0f6c2c10"), "Вівсянка"))')
CHOCO=$(python3 -c 'import uuid; print(uuid.uuid5(uuid.UUID("6f1c1d5e-1a3b-4d2a-9a51-1b6a0f6c2c10"), "Шоколад чорний"))')

TMP_ENTRY=$(mktemp); trap 'rm -f "$TMP_ENTRY"' EXIT

step() { printf '\n\033[1;36m=== %s ===\033[0m\n' "$*"; }
run() { printf '\033[2m$ %s\033[0m\n' "$*"; eval "$@"; }

wait_routes() {
  for _ in $(seq 60); do
    if curl -fs "$GW/api/catalog/health" >/dev/null && curl -fs "$GW/api/diary/health" >/dev/null \
       && curl -fs "$GW/api/goals/health" >/dev/null && curl -fs "$GW/api/analytics/health" >/dev/null; then
      return 0
    fi
    sleep 2
  done
  echo "gateway routes are not ready" >&2; exit 1
}

consul_instances() {
  curl -s "$CONSUL/v1/health/service/$1?passing=true" \
    | jq -r '.[] | "  \(.Service.ID)  \(.Service.Address):\(.Service.Port)  check=\(.Checks[-1].Status)"'
}

step "0. Контейнери"
run docker compose ps --format "'table {{.Service}}\t{{.Name}}\t{{.Status}}'"
wait_routes

step "1. Service discovery: зареєстровані в Consul сервіси"
run "curl -s $CONSUL/v1/catalog/services | jq -c ."
for svc in catalog diary goals analytics notification; do
  echo "$svc:"; consul_instances "$svc"
done

step "2. Синхронний ланцюжок: gateway -> diary -> catalog -> goals (кожен дописує до рядка)"
run "curl -s -X POST $GW/api/diary/chain -H 'Content-Type: application/json' \
  -d '{\"message\":\"client\",\"route\":[\"catalog\",\"goals\"]}' | jq ."

step "3. Балансування на gateway (Traefik round-robin): 6 запитів до catalog"
for _ in $(seq 6); do
  curl -s -D - -o /dev/null "$GW/api/catalog/whoami" | grep -i '^x-instance' | tr -d '\r'
done

step "4. Асинхронно (хореографія): goals -> DailyTargetRecalculated -> diary.CalorieLimit"
run "curl -s -X PUT $GW/api/goals/goals/$USER_ID -H 'Content-Type: application/json' \
  -d '{\"sex\":\"MALE\",\"age\":25,\"height_cm\":180,\"weight_kg\":80,\"activity_level\":1.2,\"goal_type\":\"LOSE\",\"rate_kg_per_week\":0.5}' | jq ."
sleep 2
run "curl -s $GW/api/diary/diary/$USER_ID/$DAY | jq '{limit_kcal, remaining_kcal, served_by}'"

step "5. Додаємо записи: diary синхронно питає catalog, події йдуть в outbox -> RabbitMQ"
run "curl -s -X POST $GW/api/diary/diary/$USER_ID/$DAY/entries -H 'Content-Type: application/json' \
  -d '{\"product_id\":\"$OATS\",\"meal_type\":\"BREAKFAST\",\"grams\":250}' | tee $TMP_ENTRY | jq ."
ENTRY_ID=$(jq -r .entry.id "$TMP_ENTRY")
run "curl -s -X POST $GW/api/diary/diary/$USER_ID/$DAY/entries -H 'Content-Type: application/json' \
  -d '{\"product_id\":\"$CHOCO\",\"meal_type\":\"SNACK\",\"grams\":200}' | jq '{entry: {product: .entry.product_name, status: .entry.status}, saga_id, trace}'"
sleep 3
run "curl -s $GW/api/diary/diary/$USER_ID/$DAY | jq '{entries: [.entries[] | {product_name, status}], totals_kcal: .totals.kcal, limit_kcal}'"
run "curl -s -X POST $GW/api/goals/goals/$USER_ID/weights -H 'Content-Type: application/json' -d '{\"weight_kg\":79.4}' | jq -c ."
sleep 2
echo "Хто опублікував і хто спожив події (outbox relay -> RabbitMQ -> консьюмери):"
docker compose logs --no-log-prefix diary goals analytics | grep -E "published|consumed" | tail -8

step "6. Read model analytics-service (наповнено подіями FoodEntryAdded / WeightRecorded)"
run "curl -s '$GW/api/analytics/stats/$USER_ID?days=1&until=$DAY' | jq ."
echo "Видаляємо запис -> FoodEntryRemoved -> analytics віднімає його:"
run "curl -s -o /dev/null -w 'HTTP %{http_code}\\n' -X DELETE $GW/api/diary/diary/entries/$ENTRY_ID"
sleep 2
run "curl -s '$GW/api/analytics/stats/$USER_ID?days=1&until=$DAY' | jq -c '.days'"

step "7. notification-service спожив DailyLimitExceeded / GoalSet"
run "docker compose logs --no-log-prefix notification | grep -E 'PUSH' | grep -E '$USER_ID|catalog-admins' | tail -5"

step "8. Створення продукту -> ProductCreated -> notification"
run "curl -s -X POST $GW/api/catalog/products -H 'Content-Type: application/json' \
  -d '{\"name\":\"Сирники $USER_ID\",\"per_100g\":{\"kcal\":220,\"protein\":15,\"fat\":9,\"carbs\":20}}' | jq '{id,name,served_by}'"
sleep 2
run "docker compose logs --no-log-prefix notification | grep 'Сирники $USER_ID' | tail -1"

step "9. Черги RabbitMQ (кількість консьюмерів і повідомлень)"
run "docker compose exec -T rabbitmq rabbitmqctl -q list_queues name messages consumers"

step "10. Горизонтальне масштабування: catalog=3, analytics=2"
run docker compose up -d --no-recreate --scale catalog=3 --scale analytics=2 catalog analytics
sleep 12
echo "catalog у Consul:"; consul_instances catalog
echo "Розподіл 9 запитів через gateway:"
for _ in $(seq 9); do
  curl -s "$GW/api/catalog/whoami" | jq -r .instance
done | sort | uniq -c
echo "Розподіл 6 викликів diary -> catalog (client-side round-robin у diary):"
for _ in $(seq 6); do
  curl -s -X POST "$GW/api/diary/chain" -H 'Content-Type: application/json' \
    -d '{"message":"x","route":["catalog"]}' | jq -r '.hops[1].instance'
done | sort | uniq -c
run "docker compose exec -T rabbitmq rabbitmqctl -q list_queues name consumers | grep analytics"

step "11. Відмова catalog: retry -> fallback на кеш FoodSnapshot -> circuit breaker"
run docker compose stop catalog
sleep 3
echo "Продукт, що вже є в локальному кеші diary (вівсянка):"
run "curl -s -X POST $GW/api/diary/diary/$USER_ID/$DAY/entries -H 'Content-Type: application/json' \
  -d '{\"product_id\":\"$OATS\",\"meal_type\":\"DINNER\",\"grams\":50}' | jq '{entry: .entry.product_name, trace}'"
echo "Невідомий продукт (кешу немає) -> 503; після 3 відмов breaker у кожній репліці diary переходить в OPEN:"
for _ in $(seq 6); do
  curl -s -w '  HTTP %{http_code}\n' -X POST "$GW/api/diary/diary/$USER_ID/$DAY/entries" \
    -H 'Content-Type: application/json' \
    -d '{"product_id":"00000000-0000-0000-0000-000000000001","meal_type":"DINNER","grams":50}'
done

step "12. Відновлення"
run docker compose up -d --scale catalog=2 --scale analytics=1 catalog analytics
echo "Готово."
