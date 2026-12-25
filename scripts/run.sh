#!/usr/bin/env bash
# 前台运行脚本（systemd 的 ExecStart 也调用本脚本）
set -euo pipefail

ROOT_DIR="${RELAY_APP_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
ENV_FILE="${RELAY_ENV_FILE:-/etc/moviepilot-relay-gateway/relay-gateway.env}"

if [[ -f "$ENV_FILE" ]]; then
  set -a
  # shellcheck disable=SC1090
  . "$ENV_FILE"
  set +a
fi

HOST="${RELAY_HOST:-127.0.0.1}"
PORT="${RELAY_PORT:-18787}"

UVICORN="$ROOT_DIR/venv/bin/uvicorn"
if [[ ! -x "$UVICORN" ]]; then
  UVICORN="$(command -v uvicorn || true)"
fi
if [[ -z "$UVICORN" || ! -x "$UVICORN" ]]; then
  echo "未找到 uvicorn，请先运行 scripts/install.sh 或激活虚拟环境。" >&2
  exit 1
fi

cd "$ROOT_DIR"
exec "$UVICORN" app:app --host "$HOST" --port "$PORT" --no-access-log
