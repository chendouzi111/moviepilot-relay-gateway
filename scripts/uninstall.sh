#!/usr/bin/env bash
# MoviePilot Relay Gateway 本地卸载脚本
set -euo pipefail

INSTALL_DIR="${INSTALL_DIR:-/opt/moviepilot-relay-gateway}"
CONFIG_DIR="${CONFIG_DIR:-/etc/moviepilot-relay-gateway}"
DATA_DIR="${DATA_DIR:-/var/lib/moviepilot-relay-gateway}"
SERVICE_NAME="${SERVICE_NAME:-moviepilot-relay-gateway}"
RUN_USER="${RUN_USER:-relay-gateway}"
PURGE=0
REMOVE_USER=0

for arg in "$@"; do
  case "$arg" in
    --purge) PURGE=1 ;;
    --remove-user) REMOVE_USER=1 ;;
    -h|--help)
      cat <<'EOF'
用法: sudo INSTALL_DIR=... CONFIG_DIR=... DATA_DIR=... SERVICE_NAME=... RUN_USER=... \
        scripts/uninstall.sh [--purge] [--remove-user]
默认移除服务与程序目录；--purge 同时删除配置目录和数据目录；--remove-user 同时删除运行用户。
EOF
      exit 0 ;;
    *) echo "未知参数: $arg（使用 --help）" >&2; exit 2 ;;
  esac
done

if [[ "$(id -u)" -ne 0 ]]; then
  echo "请使用 root 运行卸载脚本（sudo ...）" >&2
  exit 1
fi

echo "[1/4] 停止并禁用 systemd 服务 $SERVICE_NAME..."
if command -v systemctl >/dev/null 2>&1; then
  systemctl disable --now "$SERVICE_NAME" >/dev/null 2>&1 || true
fi
rm -f "/etc/systemd/system/${SERVICE_NAME}.service"
if command -v systemctl >/dev/null 2>&1; then
  systemctl daemon-reload || true
fi

echo "[2/4] 删除程序目录 $INSTALL_DIR..."
rm -rf "$INSTALL_DIR"

if [[ "$PURGE" -eq 1 ]]; then
  echo "[3/4] 删除配置与数据目录..."
  rm -rf "$CONFIG_DIR" "$DATA_DIR"
else
  echo "[3/4] 保留配置与数据（$CONFIG_DIR、$DATA_DIR）；需要彻底清理请加 --purge"
fi

if [[ "$REMOVE_USER" -eq 1 ]]; then
  echo "[4/4] 删除运行用户 $RUN_USER..."
  if id "$RUN_USER" >/dev/null 2>&1; then
    userdel "$RUN_USER" >/dev/null 2>&1 || true
  fi
else
  echo "[4/4] 保留运行用户 $RUN_USER（如需删除请加 --remove-user）"
fi

echo "卸载完成：$SERVICE_NAME"
