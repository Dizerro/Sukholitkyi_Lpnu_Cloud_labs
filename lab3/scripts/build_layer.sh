#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT="$ROOT/terraform/build/layer"
CA_URL="${RDS_CA_URL:-https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem}"

rm -rf "$OUT"
mkdir -p "$OUT/python"

python3 -m pip install --quiet --disable-pip-version-check --no-compile --only-binary=:all: \
  --target "$OUT/python" -r "$ROOT/functions/layer/requirements.txt"

cp -r "$ROOT/functions/common/iot_common" "$OUT/python/iot_common"
curl -fsSL -o "$OUT/python/iot_common/rds-global-bundle.pem" "$CA_URL"

find "$OUT" -name '__pycache__' -type d -prune -exec rm -rf {} +
echo "шар зібрано: $OUT ($(du -sh "$OUT" | cut -f1))"
