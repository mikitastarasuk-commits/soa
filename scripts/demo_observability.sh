#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."

GW=${GW:-http://localhost:8088}
PROM=${PROM:-http://localhost:9090}
AM=${AM:-http://localhost:9093}
JAEGER=${JAEGER:-http://localhost:16686}
LOKI=${LOKI:-http://localhost:3100}
DAY=$(date +%F)
OATS=$(python3 -c 'import uuid; print(uuid.uuid5(uuid.UUID("6f1c1d5e-1a3b-4d2a-9a51-1b6a0f6c2c10"), "Вівсянка"))')
CATALOGS=$(docker compose ps -q catalog)
CATALOG_1=$(head -1 <<<"$CATALOGS")
ANALYTICS=$(docker compose ps -q analytics)

step() { printf '\n\033[1;36m=== %s ===\033[0m\n' "$*"; }
prom() { curl -s "$PROM/api/v1/query" --data-urlencode "query=$1" | jq -r '.data.result[] | "  \(.metric | del(.__name__) | to_entries | map("\(.key)=\(.value)") | join(" ")): \(.value[1])"'; }
incidents() {
  docker compose exec -T postgres psql -U incidents -d incidents -P pager=off -c \
    "SELECT key, status, severity, alertname, service, left(title, 60) AS title, ai_model, auto_remediation, occurrences FROM incidents ORDER BY id"
}
wait_alert() {
  local name=$1 state=$2
  for _ in $(seq 60); do
    local found
    found=$(curl -s "$AM/api/v2/alerts?active=true" | jq -r --arg n "$name" '[.[] | select(.labels.alertname == $n)] | length')
    if { [ "$state" = firing ] && [ "$found" -gt 0 ]; } || { [ "$state" = resolved ] && [ "$found" -eq 0 ]; }; then
      echo "  $name: $state ($(date +%T))"; return 0
    fi
    sleep 5
  done
  echo "  $name: still not $state" >&2
}
netem() {
  for c in $CATALOGS; do
    docker run --rm --net "container:$c" --cap-add NET_ADMIN nicolaka/netshoot:v0.14 tc qdisc "$@" dev eth0 root netem delay 700ms 100ms 2>/dev/null || true
  done
}
cleanup() { docker unpause "$CATALOG_1" "$ANALYTICS" >/dev/null 2>&1 || true; netem del; kill "${LOAD_PID:-0}" 2>/dev/null || true; }
trap cleanup EXIT

step "0. Фонове навантаження: 8 запитів/с через gateway (scripts/load.py)"
uv run python scripts/load.py --rps 8 --duration 1500 > /dev/null &
LOAD_PID=$!
sleep 60

step "1.a Метрики координатора (Traefik) і шардів (інстансів сервісів)"
echo "Gateway p50 / p95 / p99, с:"
for q in 0.50 0.95 0.99; do
  prom "histogram_quantile($q, sum by (le) (rate(traefik_entrypoint_request_duration_seconds_bucket{entrypoint=\"web\"}[1m])))"
done
echo "p99 за сервісами, с:"
prom 'service:http_request_duration_seconds:p99'
echo "p95 за інстансами catalog і diary, с:"
prom 'histogram_quantile(0.95, sum by (service, instance, le) (rate(calorietrack_http_request_duration_seconds_bucket{service=~"catalog|diary"}[1m])))'
echo "Throughput, запитів/с:"
prom 'sum by (service) (rate(calorietrack_http_requests_total[1m]))'
echo "Частка 5xx:"
prom 'sum by (service) (rate(calorietrack_http_requests_total{status=~"5.."}[1m])) / sum by (service) (rate(calorietrack_http_requests_total[1m]))'
echo "Replication lag p95 за чергами, с:"
prom 'histogram_quantile(0.95, sum by (queue, le) (rate(calorietrack_event_lag_seconds_bucket[1m])))'

step "1.b Один запит наскрізь: X-Trace-Id -> Jaeger -> Loki"
TOKEN=$(./scripts/agent_token.sh)
TRACE=$(curl -s -D - -o /dev/null -X POST "$GW/api/diary/diary/trace-demo/$DAY/entries" \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d "{\"product_id\":\"$OATS\",\"meal_type\":\"DINNER\",\"grams\":120}" | grep -i '^x-trace-id' | awk '{print $2}' | tr -d '\r')
echo "X-Trace-Id: $TRACE"
sleep 12
curl -s "$JAEGER/api/traces/$TRACE" | jq -r '.data[0] as $t | $t.spans
  | map(select(.operationName | test("^(EntryPoint|POST|GET /products|publish|consume)")))
  | sort_by(.startTime) | .[] | "  \($t.processes[.processID].serviceName | .[0:10]) \(.operationName) \(.duration / 1000 | floor)ms"'
echo "Логи цього запиту в Loki (trace_id=$TRACE):"
curl -s -G "$LOKI/loki/api/v1/query_range" --data-urlencode "query={service_name=~\".+\"} | trace_id=\"$TRACE\"" \
  --data-urlencode "limit=20" --data-urlencode "direction=forward" --data-urlencode "start=$(( $(date +%s) - 120 ))000000000" \
  | jq -r '.data.result[].values[][1]' | jq -r '"  \(.service)[\(.instance[0:6])] \(.message)"' | sort -u | head -12

step "2.a Інцидент: інстанс catalog не відповідає (docker pause)"
docker pause "$CATALOG_1" >/dev/null
wait_alert ServiceInstanceDown firing
sleep 25
incidents
docker unpause "$CATALOG_1" >/dev/null
wait_alert ServiceInstanceDown resolved

step "2.b Інцидент: analytics зупинено, read model відстає (replication lag)"
docker pause "$ANALYTICS" >/dev/null
wait_alert QueueBacklog firing
prom 'rabbitmq_detailed_queue_messages_ready{queue="analytics.events"}'
sleep 20
docker unpause "$ANALYTICS" >/dev/null
wait_alert ReplicationLagHigh firing
prom 'histogram_quantile(0.95, sum by (queue, le) (rate(calorietrack_event_lag_seconds_bucket[1m])))'
echo "Наслідок для бізнесу: саги, скасовані за таймаутом, поки analytics мовчав:"
prom 'sum by (outcome) (increase(calorietrack_sagas_total[5m]))'
sleep 25
incidents

step "2.c Інцидент: деградація catalog (+700 мс мережевої затримки, tc netem) -> p99 diary"
netem add
wait_alert HighLatencyP99 firing
prom 'service:http_request_duration_seconds:p99'
sleep 25
incidents
netem del
wait_alert HighLatencyP99 resolved

step "3. Тікети після вирішення (n8n закриває їх за resolved-сповіщеннями Alertmanager)"
sleep 70
incidents
