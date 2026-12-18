#!/usr/bin/env bash
set -euo pipefail

TF="$(cd "$(dirname "${BASH_SOURCE[0]}")/../terraform" && pwd)"
FN="$(terraform -chdir="$TF" output -raw processor_function_name)"
OUT="$(mktemp)"

aws lambda invoke --function-name "$FN" --cli-binary-format raw-in-base64-out \
  --payload '{"action":"stats"}' "$OUT" --query 'FunctionError' --output text
python3 -m json.tool "$OUT"
rm -f "$OUT"
