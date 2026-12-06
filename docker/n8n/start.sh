#!/bin/sh
set -e
if [ ! -f /home/node/.n8n/.bootstrapped ]; then
  n8n start &
  pid=$!
  until wget -qO- http://localhost:5678/healthz/readiness >/dev/null 2>&1; do sleep 2; done
  sleep 5
  kill "$pid"
  wait "$pid" || true
  touch /home/node/.n8n/.bootstrapped
fi
n8n import:credentials --input=/import/credentials.json
n8n import:workflow --input=/import/incident-response.json
n8n publish:workflow --id=calorietrackIncidents
exec n8n start
