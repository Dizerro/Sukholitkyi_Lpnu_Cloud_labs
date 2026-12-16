#!/usr/bin/env bash
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TF="$HERE/../terraform"
EMU="$HERE/../emulator"
DURATION="${DURATION:-30}"
PURGE_WAIT="${PURGE_WAIT:-62}"
SETTLE_WAIT="${SETTLE_WAIT:-60}"
PY="$EMU/.venv/bin/python"
[ -x "$PY" ] || PY=python3

step() { printf '\n[%s] %s\n' "$(date -u +%T)" "$*"; }

countdown() {
  local i
  printf '  чекаю %s с: ' "$1"
  for i in $(seq 1 "$1"); do printf '.'; sleep 1; done
  printf '\n'
}

step "читаю параметри з Terraform"
INGEST_URL=$(terraform -chdir="$TF" output -raw ingest_url) || exit 1
API_KEY=$(terraform -chdir="$TF" output -raw api_key) || exit 1
QUEUE_URL=$(terraform -chdir="$TF" output -raw queue_url) || exit 1
FN=$(terraform -chdir="$TF" output -raw receiver_function_name) || exit 1
echo "  функція: $FN"
echo "  адреса:  $INGEST_URL"

wait_updated() {
  local i st
  for i in $(seq 1 60); do
    st=$(aws lambda get-function-configuration --function-name "$FN" --query LastUpdateStatus --output text)
    if [ "$st" = "Successful" ]; then echo "  оновлення завершено"; return 0; fi
    echo "  статус оновлення: $st"
    sleep 3
  done
  echo "  не дочекались завершення оновлення функції"
  return 1
}

make_cold() {
  step "скидаю теплі середовища функції ($1)"
  aws lambda update-function-configuration --function-name "$FN" \
    --environment "Variables={QUEUE_URL=$QUEUE_URL,API_KEY=$API_KEY,LOG_LEVEL=INFO,COLD=$1-$(date +%s)}" \
    --query LastUpdateStatus --output text > /dev/null || return 1
  wait_updated
}

queue_depth() {
  aws sqs get-queue-attributes --queue-url "$QUEUE_URL" \
    --attribute-names ApproximateNumberOfMessages \
    --query Attributes.ApproximateNumberOfMessages --output text
}

step "очищаю чергу"
aws sqs purge-queue --queue-url "$QUEUE_URL" || echo "  (очищення не вдалось або вже триває, продовжую)"
countdown "$PURGE_WAIT"

make_cold A || exit 1
step "прогін A: БЕЗ повторів, холодна функція, $DURATION с"
(cd "$EMU" && EMULATOR_RETRIES=0 EMULATOR_URL="$INGEST_URL" EMULATOR_API_KEY="$API_KEY" \
  "$PY" emulator.py --config config.example.toml --duration "$DURATION")
echo "  код завершення емулятора: $?"

make_cold B || exit 1
step "прогін B: З повторами, холодна функція, $DURATION с"
(cd "$EMU" && EMULATOR_URL="$INGEST_URL" EMULATOR_API_KEY="$API_KEY" \
  "$PY" emulator.py --config config.example.toml --duration "$DURATION")
echo "  код завершення емулятора: $?"

step "чекаю, поки лічильник черги наздожене"
countdown "$SETTLE_WAIT"
step "повідомлень у черзі: $(queue_depth)"
echo
echo "Далі: terraform apply у lab3/terraform поверне змінні середовища функції до стану з коду."
