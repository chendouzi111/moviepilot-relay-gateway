#!/usr/bin/env bash
# MoviePilot Relay Gateway 本地安装脚本
# 生成 venv、安装依赖、写入配置与数据目录，并安装 systemd 进程守护服务。
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SOURCE_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

INSTALL_DIR="${INSTALL_DIR:-/opt/moviepilot-relay-gateway}"
CONFIG_DIR="${CONFIG_DIR:-/etc/moviepilot-relay-gateway}"
DATA_DIR="${DATA_DIR:-/var/lib/moviepilot-relay-gateway}"
SERVICE_NAME="${SERVICE_NAME:-moviepilot-relay-gateway}"
RUN_USER="${RUN_USER:-relay-gateway}"
PYTHON_BIN="${PYTHON_BIN:-python3}"
RELAY_HOST="${RELAY_HOST:-127.0.0.1}"
RELAY_PORT="${RELAY_PORT:-18787}"
RELAY_PUBLIC_BASE_URL="${RELAY_PUBLIC_BASE_URL:-https://relay.example.com}"
NO_START=0

for arg in "$@"; do
  case "$arg" in
    --no-start) NO_START=1 ;;
    -h|--help)
      cat <<'EOF'
用法: sudo INSTALL_DIR=/opt/moviepilot-relay-gateway CONFIG_DIR=/etc/moviepilot-relay-gateway \
        DATA_DIR=/var/lib/moviepilot-relay-gateway SERVICE_NAME=moviepilot-relay-gateway \
        RUN_USER=relay-gateway scripts/install.sh [--no-start]
可用环境变量覆盖默认安装路径、systemd 服务名、运行用户、监听地址/端口。
EOF
      exit 0 ;;
    *) echo "未知参数: $arg（使用 --help）" >&2; exit 2 ;;
  esac
done

if [[ "$(id -u)" -ne 0 ]]; then
  echo "请使用 root 运行安装脚本（sudo ...）" >&2
  exit 1
fi

if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
  echo "未找到 Python: $PYTHON_BIN（需要 Python 3.10+，建议 3.11）" >&2
  exit 1
fi

if ! command -v systemctl >/dev/null 2>&1; then
  echo "当前系统没有 systemd（未找到 systemctl），本地安装需要 systemd 进程守护。" >&2
  exit 1
fi

if [[ ! -f "$SOURCE_ROOT/app.py" || ! -f "$SOURCE_ROOT/requirements.txt" ]]; then
  echo "未找到 app.py / requirements.txt，请在仓库根目录对应的 scripts/ 下运行。" >&2
  exit 1
fi

echo "[1/6] 创建目录并复制程序文件..."
install -d -m 755 "$INSTALL_DIR" "$INSTALL_DIR/scripts"
install -m 644 "$SOURCE_ROOT/app.py" "$SOURCE_ROOT/requirements.txt" "$INSTALL_DIR/"
install -m 755 "$SCRIPT_DIR/run.sh" "$SCRIPT_DIR/daemon.sh" "$SCRIPT_DIR/uninstall.sh" "$INSTALL_DIR/scripts/"
install -m 644 "$SCRIPT_DIR/relay-gateway.service.in" "$INSTALL_DIR/scripts/"

echo "[2/6] 创建运行用户 $RUN_USER..."
if ! id "$RUN_USER" >/dev/null 2>&1; then
  NOLOGIN="$(command -v nologin || echo /usr/sbin/nologin)"
  useradd --system --user-group --home-dir "$DATA_DIR" --shell "$NOLOGIN" "$RUN_USER"
  echo "已创建系统用户 $RUN_USER"
fi
RUN_GROUP="$(id -gn "$RUN_USER")"

install -d -m 755 "$CONFIG_DIR"
install -d -m 750 "$DATA_DIR"
chown -R "$RUN_USER:$RUN_GROUP" "$DATA_DIR"

echo "[3/6] 创建 Python 虚拟环境并安装依赖..."
if [[ ! -x "$INSTALL_DIR/venv/bin/python" ]]; then
  if ! "$PYTHON_BIN" -m venv "$INSTALL_DIR/venv" >/dev/null 2>&1; then
    echo "系统 Python 缺少 ensurepip/venv，回退使用 --without-pip --system-site-packages（需要系统已安装 pip3）。"
    rm -rf "$INSTALL_DIR/venv"
    "$PYTHON_BIN" -m venv --without-pip --system-site-packages "$INSTALL_DIR/venv"
  fi
fi
if ! "$INSTALL_DIR/venv/bin/python" -m pip --version >/dev/null 2>&1; then
  echo "虚拟环境内没有可用的 pip；请安装 python3-venv/ensurepip 后重试。" >&2
  exit 1
fi
"$INSTALL_DIR/venv/bin/python" -m pip install -r "$INSTALL_DIR/requirements.txt" --disable-pip-version-check -q

echo "[4/6] 写入配置..."
ENV_FILE="$CONFIG_DIR/relay-gateway.env"
if [[ ! -f "$ENV_FILE" ]]; then
  umask 077
  cat > "$ENV_FILE" <<EOF
# MoviePilot Relay Gateway 本地安装配置（由 install.sh 生成）
RELAY_DB=$DATA_DIR/relay.db
RELAY_MASTER_KEY_FILE=$DATA_DIR/master.key
RELAY_HOST=$RELAY_HOST
RELAY_PORT=$RELAY_PORT
RELAY_PUBLIC_BASE_URL=$RELAY_PUBLIC_BASE_URL
RELAY_HUB_URL=https://relay.example.com/hub
RELAY_HUB_GATEWAY_ID=
RELAY_HUB_GATEWAY_SECRET=
RELAY_ADMIN_USERNAME=admin
RELAY_ADMIN_PASSWORD=
RELAY_COOKIE_SECURE=1
RELAY_NEW_SITE_AUTH_DEFAULT=pending
RELAY_SESSION_TTL=2592000
RELAY_PAIR_TTL=120
RELAY_REQ_TIMEOUT=90
RELAY_HUB_ENABLED=0
RELAY_HUB_URL=
RELAY_HUB_GATEWAY_ID=
RELAY_HUB_GATEWAY_SECRET=
EOF
  umask 022
  echo "已生成 $ENV_FILE，请按需填写微信/域名等配置。"
else
  echo "保留已有配置：$ENV_FILE"
fi
chown "root:$RUN_GROUP" "$ENV_FILE"
chmod 640 "$ENV_FILE"
chmod 755 "$INSTALL_DIR/scripts/"*.sh

echo "[5/6] 安装 systemd 服务 $SERVICE_NAME..."
UNIT_PATH="/etc/systemd/system/${SERVICE_NAME}.service"
sed \
  -e "s|@INSTALL_DIR@|$INSTALL_DIR|g" \
  -e "s|@CONFIG_DIR@|$CONFIG_DIR|g" \
  -e "s|@DATA_DIR@|$DATA_DIR|g" \
  -e "s|@SERVICE_NAME@|$SERVICE_NAME|g" \
  -e "s|@RUN_USER@|$RUN_USER|g" \
  -e "s|@RUN_GROUP@|$RUN_GROUP|g" \
  "$SCRIPT_DIR/relay-gateway.service.in" > "$UNIT_PATH"
chmod 644 "$UNIT_PATH"
systemctl daemon-reload
systemctl enable "$SERVICE_NAME" >/dev/null

echo "[6/6] 启动并检查服务..."
if [[ "$NO_START" -eq 1 ]]; then
  echo "已跳过启动（--no-start）。稍后执行：systemctl start $SERVICE_NAME"
else
  systemctl restart "$SERVICE_NAME"
  sleep 2
  if ! systemctl is-active --quiet "$SERVICE_NAME"; then
    echo "服务启动失败，日志如下：" >&2
    systemctl --no-pager --full status "$SERVICE_NAME" >&2 || true
    journalctl -u "$SERVICE_NAME" -n 30 --no-pager >&2 || true
    exit 1
  fi
  systemctl --no-pager --full status "$SERVICE_NAME" | sed -n '1,12p'
fi

cat <<EOF

本地安装完成。
- 程序目录：$INSTALL_DIR
- 配置文件：$ENV_FILE
- 数据目录：$DATA_DIR
- 服务管理：SERVICE_NAME=$SERVICE_NAME scripts/daemon.sh {start|stop|restart|status|logs}
- 访问地址：http://$RELAY_HOST:$RELAY_PORT/admin （默认仅本机；生产请配置 Nginx HTTPS 反代）
- 卸载：sudo INSTALL_DIR=$INSTALL_DIR CONFIG_DIR=$CONFIG_DIR DATA_DIR=$DATA_DIR SERVICE_NAME=$SERVICE_NAME RUN_USER=$RUN_USER $INSTALL_DIR/scripts/uninstall.sh --purge --remove-user
EOF
