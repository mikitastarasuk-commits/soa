#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."

GW=${GW:-http://localhost:8088}
KC=${KC:-http://localhost:8180}
REALM_URL="$KC/realms/calorietrack"
DAY=$(date +%F)
OATS=$(python3 -c 'import uuid; print(uuid.uuid5(uuid.UUID("6f1c1d5e-1a3b-4d2a-9a51-1b6a0f6c2c10"), "Вівсянка"))')
GOAL='{"sex":"FEMALE","age":25,"height_cm":168,"weight_kg":60,"activity_level":1.4,"goal_type":"MAINTAIN","rate_kg_per_week":0}'

step() { printf '\n\033[1;36m=== %s ===\033[0m\n' "$*"; }
run() { printf '\033[2m$ %s\033[0m\n' "$*"; eval "$@"; }
login() { uv run python scripts/oauth_login.py "$@"; }
claims() { cut -d. -f2 <<<"$1" | tr '_-' '/+' | base64 -d 2>/dev/null | jq -c "$2"; }
status() { curl -s -o /dev/null -w '%{http_code}' "$@"; }

for _ in $(seq 60); do
  curl -fs "$REALM_URL/.well-known/openid-configuration" >/dev/null && curl -fs "$GW/api/diary/health" >/dev/null && break
  sleep 2
done

step "1. CORS: preflight від cad.kpi.ua проходить через Traefik до сервісу"
run "curl -s -o /dev/null -D - -X OPTIONS $GW/api/catalog/products \
  -H 'Origin: https://cad.kpi.ua' -H 'Access-Control-Request-Method: GET' \
  -H 'Access-Control-Request-Headers: authorization' | grep -i '^HTTP\|^access-control'"

step "1.1 CORS: на звичайній відповіді (навіть 401) є Access-Control-Allow-Origin для cad.kpi.ua"
run "curl -s -o /dev/null -D - $GW/api/catalog/products -H 'Origin: https://cad.kpi.ua' | grep -i '^HTTP\|^access-control'"

step "1.2 CORS: чужий origin не отримує дозволу"
run "curl -s -D - -X OPTIONS $GW/api/catalog/products -H 'Origin: https://evil.example' \
  -H 'Access-Control-Request-Method: GET' | grep -i '^HTTP\|^access-control\|Disallowed'"

step "2. Keycloak: OIDC discovery реалму calorietrack"
run "curl -s $REALM_URL/.well-known/openid-configuration | jq '{issuer, authorization_endpoint, token_endpoint, jwks_uri, code_challenge_methods_supported, grant_types_supported: [.grant_types_supported[] | select(. == \"authorization_code\" or . == \"client_credentials\")]}'"
run "curl -s $REALM_URL/.well-known/openid-configuration | jq -c '[.scopes_supported[] | select(test(\":\"))]'"

step "3. Без токена: 401 + WWW-Authenticate"
run "curl -s -D - $GW/api/diary/diary/someone/$DAY | grep -i '^HTTP\|^www-auth\|detail'"

step "4. Authorization Code + PKCE: alice входить через форму Keycloak (клієнт calorietrack-web)"
run "login alice alice --show flow"
ALICE=$(login alice alice)
ALICE_ID=$(curl -s -H "Authorization: Bearer $ALICE" "$GW/api/goals/auth/me" | jq -r .subject)
run "curl -s -H \"Authorization: Bearer \$ALICE\" $GW/api/goals/auth/me | jq -c ."

step "5. Scopes: за замовчуванням токен має лише :read, тому запис → 403 insufficient_scope"
run "curl -s -D - -X PUT $GW/api/goals/goals/$ALICE_ID -H \"Authorization: Bearer \$ALICE\" \
  -H 'Content-Type: application/json' -d '$GOAL' | grep -i '^HTTP\|^www-auth\|detail'"

step "5.1 Запитуємо опційні scopes goals:write diary:write — тепер можна писати"
ALICE_RW=$(login alice alice --scope "openid goals:write diary:write catalog:write")
claims "$ALICE_RW" '.scope'
run "curl -s -X PUT $GW/api/goals/goals/$ALICE_ID -H \"Authorization: Bearer \$ALICE_RW\" \
  -H 'Content-Type: application/json' -d '$GOAL' | jq -c '{user_id, kcal, protein_g}'"
run "curl -s -X POST $GW/api/diary/diary/$ALICE_ID/$DAY/entries -H \"Authorization: Bearer \$ALICE_RW\" \
  -H 'Content-Type: application/json' -d '{\"product_id\":\"$OATS\",\"meal_type\":\"BREAKFAST\",\"grams\":80}' | jq '{trace, status: .entry.status}'"

step "6. Багаторівнева авторизація: scope catalog:write є, ролі catalog-admin нема → 403"
run "curl -s -X POST $GW/api/catalog/products -H \"Authorization: Bearer \$ALICE_RW\" -H 'Content-Type: application/json' \
  -d '{\"name\":\"Тест\",\"per_100g\":{\"kcal\":100,\"protein\":1,\"fat\":1,\"carbs\":1}}' -w ' HTTP %{http_code}\n'"
ADMIN=$(login admin admin --scope "openid catalog:write")
run "curl -s -X POST $GW/api/catalog/products -H \"Authorization: Bearer \$ADMIN\" -H 'Content-Type: application/json' \
  -d '{\"name\":\"Тест адміна $(date +%s)\",\"per_100g\":{\"kcal\":100,\"protein\":1,\"fat\":1,\"carbs\":1}}' | jq -c '{id, name}'"

step "7. Власність даних: alice читає щоденник іншого користувача → 403"
run "curl -s $GW/api/diary/diary/someone-else/$DAY -H \"Authorization: Bearer \$ALICE_RW\" -w ' HTTP %{http_code}\n'"

step "8. Сторонній identity provider: bob входить через «Login with Partner SSO» (реалм partner)"
run "login bob bob --idp partner-sso --show flow"

step "9. Client Credentials: AI-агенти (calorietrack-agents) з роллю trusted-service діють від імені користувача"
AGENTS=$(curl -s -d grant_type=client_credentials -d client_id=calorietrack-agents -d client_secret=agents-secret \
  "$REALM_URL/protocol/openid-connect/token" | jq -r .access_token)
claims "$AGENTS" '{azp, preferred_username, roles: .realm_access.roles, scope}'
run "curl -s $GW/api/diary/diary/$ALICE_ID/$DAY -H \"Authorization: Bearer \$AGENTS\" | jq -c '{user_id, entries: (.entries | length), totals}'"

step "10. Підроблений токен: змінили payload (scope), підпис не збігається → 401"
FORGED_PAYLOAD=$(cut -d. -f2 <<<"$ALICE" | tr '_-' '/+' | base64 -d 2>/dev/null \
  | jq -c '.scope += " goals:write" | .realm_access.roles += ["catalog-admin"]' | base64 -w0 | tr '/+' '_-' | tr -d '=')
FORGED="$(cut -d. -f1 <<<"$ALICE").$FORGED_PAYLOAD.$(cut -d. -f3 <<<"$ALICE")"
run "curl -s -D - -X PUT $GW/api/goals/goals/$ALICE_ID -H \"Authorization: Bearer \$FORGED\" \
  -H 'Content-Type: application/json' -d '$GOAL' | grep -i '^HTTP\|^www-auth'"

step "11. Rate limiting на gateway (Traefik: 20 req/s, burst 40): 80 паралельних запитів"
run "seq 80 | xargs -P 40 -I{} curl -s -o /dev/null -w '%{http_code}\n' $GW/api/catalog/health | sort | uniq -c"
