#!/usr/bin/env bash
# 进程守护脚本：包装 systemd 服务（start/stop/restart/status/logs）
set -euo pipefail

SERVICE_NAME="${SERVICE_NAME:-moviepilot-relay-gateway}"
ACTION="${1:-status}"

if ! command -v systemctl >/dev/null 2>&1; then
  echo "当前系统没有 systemd（systemctl），无法使用守护脚本。" >&2
  exit 1
fi

case "$ACTION" in
  start)
    systemctl start "$SERVICE_NAME"
    systemctl --no-pager --full status "$SERVICE_NAME" | sed -n '1,10p'
    ;;
  stop)
    systemctl stop "$SERVICE_NAME"
    echo "已停止 $SERVICE_NAME"
    ;;
  restart)
    systemctl restart "$SERVICE_NAME"
    systemctl --no-pager --full status "$SERVICE_NAME" | sed -n '1,10p'
    ;;
  status)
    systemctl --no-pager --full status "$SERVICE_NAME"
    ;;
  logs)
    journalctl -u "$SERVICE_NAME" -n "${LINES:-100}" -f
    ;;
  enable)
    systemctl enable "$SERVICE_NAME"
    ;;
  disable)
    systemctl disable "$SERVICE_NAME"
    ;;
  *)
    echo "用法: SERVICE_NAME=moviepilot-relay-gateway $0 {start|stop|restart|status|logs|enable|disable}" >&2
    exit 2
    ;;
esac
