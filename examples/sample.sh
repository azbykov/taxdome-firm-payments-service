#!/usr/bin/env bash
# Sends the sample request from the task (page 4) to the running system and
# prints the firm balances afterwards. Needs `make up`.
#
#   examples/sample.sh                # http://localhost:8080
#   BASE_URL=http://host:port examples/sample.sh
#
# Exits with 1 unless the answer is 201.
set -euo pipefail

cd "$(dirname "$0")/.."
BASE_URL="${BASE_URL:-http://localhost:${APP_PORT:-8080}}"

echo "POST $BASE_URL/bulk_payments  (examples/sample_request.json)"
response=$(curl -sS -w '\n%{http_code}' \
    -H 'Content-Type: application/json' \
    --data-binary @examples/sample_request.json \
    "$BASE_URL/bulk_payments")
status=${response##*$'\n'}
body=${response%$'\n'*}
echo "HTTP $status"
echo "${body:-(empty body)}"

echo
echo "Balances:"
docker compose exec -T db psql -U app -d payments -q -P footer=off -c "
    SELECT name AS firm,
           to_char(balance_cents / 100.0, 'FM\$999,999,990.00') AS balance,
           balance_cents
    FROM firms ORDER BY id"

[ "$status" = "201" ]
