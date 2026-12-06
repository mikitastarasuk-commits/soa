#!/usr/bin/env bash
set -euo pipefail
KC=${KC:-http://localhost:8180}
for _ in $(seq 60); do
  token=$(curl -s -d grant_type=client_credentials -d client_id=calorietrack-agents -d client_secret=agents-secret \
    "$KC/realms/calorietrack/protocol/openid-connect/token" | jq -r '.access_token // empty' 2>/dev/null || true)
  if [ -n "$token" ]; then echo "$token"; exit 0; fi
  sleep 2
done
echo "keycloak is not ready" >&2; exit 1
