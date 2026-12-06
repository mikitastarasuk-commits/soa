#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."

TOKEN=$(./scripts/agent_token.sh)
curl() { command curl -H "Authorization: Bearer $TOKEN" "$@"; }

GW=${GW:-http://localhost:8088}
USER_ID=${USER_ID:-saga-$(date +%s)}
DAY=$(date +%F)
TIMEOUT=${SAGA_TIMEOUT_SECONDS:-15}
product_id() { python3 -c "import uuid,sys; print(uuid.uuid5(uuid.UUID('6f1c1d5e-1a3b-4d2a-9a51-1b6a0f6c2c10'), sys.argv[1]))" "$1"; }
OATS=$(product_id "Вівсянка")
CHOCO=$(product_id "Шоколад чорний")

step() { printf '\n\033[1;36m=== %s ===\033[0m\n' "$*"; }

add_entry() {
  curl -s -X POST "$GW/api/diary/diary/$USER_ID/$DAY/entries" -H 'Content-Type: application/json' \
    -d "{\"product_id\":\"$1\",\"meal_type\":\"$2\",\"grams\":$3}"
}

show_saga() {
  curl -s "$GW/api/diary/diary/sagas/$1" \
    | jq '{status, reason, log: [.log[] | "\(.at[11:23])  \(.step)\(if .detail then "  (" + .detail + ")" else "" end)  [\(.actor)]"]}'
}

show_stats() {
  curl -s "$GW/api/analytics/stats/$USER_ID?days=1&until=$DAY" | jq -c '.days'
}

step "1. Успішна SAGA: diary -> outbox -> analytics -> EntryRecorded -> diary"
RESP=$(add_entry "$OATS" BREAKFAST 250)
echo "$RESP" | jq '{entry: {product: .entry.product_name, status: .entry.status}, saga_id, trace}'
SAGA_OK=$(echo "$RESP" | jq -r .saga_id)
sleep 3
show_saga "$SAGA_OK"
echo "analytics read model:"; show_stats

step "2. Консьюмер кидає помилку -> повідомлення в DLQ -> diary компенсує"
RESP=$(add_entry "$CHOCO" SNACK 2000)
echo "$RESP" | jq '{entry: {product: .entry.product_name, kcal: .entry.nutrition.kcal, status: .entry.status}, saga_id}'
SAGA_DLQ=$(echo "$RESP" | jq -r .saga_id)
sleep 3
show_saga "$SAGA_DLQ"
echo "analytics: помилка консьюмера та запис у inbox:"
docker compose logs --no-log-prefix analytics | grep -E "ImplausibleIntakeError" | tail -1 | cut -c1-200
docker compose exec -T postgres psql -U postgres -d analytics -c \
  "SELECT event_type, status, error FROM inbox WHERE status = 'FAILED' ORDER BY received_at DESC LIMIT 1;"
echo "черги RabbitMQ (DLQ):"
docker compose exec -T rabbitmq rabbitmqctl -q list_queues name messages consumers | grep -E "name|dlq|saga"

step "3. Консьюмер недоступний -> таймаут ${TIMEOUT} с -> diary компенсує"
docker compose stop analytics
RESP=$(add_entry "$OATS" LUNCH 150)
SAGA_TO=$(echo "$RESP" | jq -r .saga_id)
echo "saga $SAGA_TO, чекаємо $((TIMEOUT + 3)) с..."
sleep $((TIMEOUT + 3))
show_saga "$SAGA_TO"

step "4. analytics повертається: пізня обробка + компенсація через FoodEntryCancelled"
docker compose start analytics
sleep 15
show_saga "$SAGA_TO" | jq -c '{status, last_steps: .log[-2:]}'
echo "analytics read model (лише підтверджений запис):"; show_stats

step "5. Підсумок щоденника"
curl -s "$GW/api/diary/diary/$USER_ID/$DAY" | jq '{entries: [.entries[] | {product_name, grams, status}], totals_kcal: .totals.kcal}'
echo "сповіщення:"
docker compose logs --no-log-prefix notification | grep "$USER_ID" | tail -3 | cut -c25-
