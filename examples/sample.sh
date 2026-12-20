#!/usr/bin/env bash
# Sends the sample request from the task (page 4) to the running system and
# prints the firm balances afterwards. Needs `make up`.
#
#   examples/sample.sh                # http://localhost:8080
#   BASE_URL=http://host:port examples/sample.sh
#   IDEMPOTENCY_KEY=batch-1 examples/sample.sh   # with an Idempotency-Key: a second
#                                                # run with the same key is a replay
#
# Exits with 1 unless the answer is 201.
set -euo pipefail

cd "$(dirname "$0")/.."
BASE_URL="${BASE_URL:-http://localhost:${APP_PORT:-8080}}"

echo "POST $BASE_URL/bulk_payments  (examples/sample_request.json)"
key_header=()
if [ -n "${IDEMPOTENCY_KEY:-}" ]; then
    key_header=(-H "Idempotency-Key: $IDEMPOTENCY_KEY")
    echo "Idempotency-Key: $IDEMPOTENCY_KEY"
fi
headers=$(mktemp)
trap 'rm -f "$headers"' EXIT
# ${a[@]+"${a[@]}"}: an empty array under `set -u` in the bash 3.2 of macOS.
response=$(curl -sS -D "$headers" -w '\n%{http_code}' \
    -H 'Content-Type: application/json' \
    ${key_header[@]+"${key_header[@]}"} \
    --data-binary @examples/sample_request.json \
    "$BASE_URL/bulk_payments")
status=${response##*$'\n'}
body=${response%$'\n'*}
echo "HTTP $status"
if grep -qi '^idempotent-replayed: *true' "$headers"; then
    echo "Idempotent-Replayed: true (a replay: nothing was changed)"
fi
echo "${body:-(empty body)}"

echo
echo "Balances:"
docker compose exec -T db psql -U app -d payments -q -P footer=off -c "
    SELECT name AS firm,
           to_char(balance_cents / 100.0, 'FM\$999,999,990.00') AS balance,
           balance_cents
    FROM firms ORDER BY id"

[ "$status" = "201" ]
